"""Core SSOT report compiler, patch ingestor, shelf builder, and standalone Markdown renderer."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import html as html_lib
import io
import json
import os
import re
import secrets
import shutil
import struct
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional, Tuple

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from agents_reports.diff_engine import diff_blocks_ir, extract_blocks_ir
from agents_reports.hooks import BridgeHooks, DefaultBridgeHooks
from agents_reports.i18n import get_all_bundles, get_strings, normalize_locale
from agents_reports.markdown_engine import compile_markdown, slugify

try:
    from PIL import Image as PILImage
except Exception:
    PILImage = None  # type: ignore[assignment]


SCHEMA_REPORT = "agents-reports/v1"
SCHEMA_META = "agents-reports/meta/v1"
SCHEMA_COMMENTS = "agents-reports/comments/v1"
SCHEMA_PATCH = "agents-reports/patch/v1"
SCHEMA_CATALOG = "agents-reports/catalog/v1"

MAX_PATCH_BYTES = 512 * 1024
BAD_PATCH_AGE_SEC = 60.0
MAX_EMBED_VERSIONS = 3
THUMB_MAX_PX = 1280
THUMB_CIRCUIT_PX = 640
THUMB_CIRCUIT_COUNT = 12

IMG_TAG_RE = re.compile(r"<img\b([^>]*?)src=([\"'])([^\"']+)\2([^>]*?)/?>", re.IGNORECASE)
MERMAID_FENCE_RE = re.compile(
    r"(^|\n)([ \t]*)(`{3,}|~{3,})[ \t]*mermaid[^\n]*\n(.*?)\n[ \t]*\3[ \t]*(?=\n|$)",
    re.DOTALL | re.IGNORECASE,
)
MATH_RE = re.compile(r"(?<!\\)\$\$[\s\S]+?\$\$|(?<!\\)\$[^\s$][^$\n]*?\$")
BUNDLE_ID_RE = re.compile(r"^[A-Za-z0-9._-]+/[0-9]{4}-[0-9]{2}-[0-9]{2}_[A-Za-z0-9._-]+$")

ASSETS_DIR = Path(__file__).resolve().parent / "assets"


def _read_asset(name: str) -> str:
    return (ASSETS_DIR / name).read_text(encoding="utf-8")


def get_cache_dir(cache_dir: Optional[str] = None) -> Path:
    if cache_dir:
        return Path(cache_dir).expanduser().resolve()
    env_cache = os.environ.get("AR_CACHE_DIR")
    if env_cache:
        return Path(env_cache).expanduser().resolve()
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(xdg).expanduser() if xdg else (Path.home() / ".cache")
    return (base / "agents-reports").resolve()


def get_paths(
    *,
    reports_dir: Optional[str] = None,
    downloads_dir: Optional[str] = None,
    cache_dir: Optional[str] = None,
    qlmd_bin: Optional[str] = None,
) -> Dict[str, Any]:
    reports_root = Path(
        reports_dir or os.environ.get("AR_REPORTS_ROOT") or "./reports"
    ).expanduser().resolve()
    dl_dir = Path(
        downloads_dir or os.environ.get("AR_DOWNLOADS_DIR") or "~/Downloads"
    ).expanduser().resolve()
    cdir = get_cache_dir(cache_dir)
    qlmd_raw = qlmd_bin or os.environ.get("AR_QLMD_BIN") or ""
    qlmd_path = Path(qlmd_raw).expanduser() if qlmd_raw else None
    return {
        "reports_root": reports_root,
        "downloads_dir": dl_dir,
        "cache_dir": cdir,
        "bad_patches_dir": cdir / "bad_patches",
        "mermaid_js": cdir / "mermaid.min.js",
        "qlmd_bin": qlmd_path,
    }


def get_reviewer() -> str:
    raw = (os.environ.get("AR_REVIEWER") or "reviewer").strip()
    return re.sub(r"[^A-Za-z0-9._-]+", "", raw) or "reviewer"


def get_agents() -> List[str]:
    raw = os.environ.get("AR_AGENTS") or "agent,reviewer"
    items = [re.sub(r"[^A-Za-z0-9._-]+", "", x.strip()) for x in raw.split(",")]
    clean = [x for x in items if x]
    return clean or ["agent", "reviewer"]


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def now_date() -> str:
    return datetime.now().astimezone().strftime("%Y-%m-%d")


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_write_text(target: Path, content: str, mode: int = 0o644) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent)
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_name, mode)
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(target: Path, obj: Any) -> None:
    atomic_write_text(target, json.dumps(obj, ensure_ascii=False, indent=2) + "\n")


def safe_json_for_script(obj: Any) -> str:
    """Serialize JSON safely for embedding inside HTML <script> tags without bloating every HTML tag."""
    return (
        json.dumps(obj, ensure_ascii=False)
        .replace("</", "\\u003c/")
        .replace("<!--", "\\u003c!--")
        .replace("-->", "--\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _read_frontmatter_header(path: Path, max_bytes: int = 16384) -> str:
    """Read only the leading YAML frontmatter block (up to max_bytes) to avoid scanning huge report bodies."""
    try:
        with path.open("rb") as fh:
            head = fh.read(max_bytes)
    except OSError:
        return ""
    text = head.decode("utf-8", errors="replace")
    if not (text.startswith("---\n") or text.startswith("---\r\n")):
        return ""
    m = re.search(r"\r?\n---\r?(?:\n|$)", text[4:])
    if m:
        return text[: 4 + m.end()]
    # Fallback for unusually large frontmatter (>16 KB)
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return text


def _inject_exactly_once(template: str, marker: str, replacement: str) -> str:
    """Replace marker in template, asserting it appears exactly once."""
    cnt = template.count(marker)
    if cnt != 1:
        raise ValueError(f"Template injection marker {marker!r} expected once, found {cnt}")
    return template.replace(marker, replacement, 1)


_LOCK_STATE = threading.local()


def _lock_depth(name: str) -> int:
    return int(getattr(_LOCK_STATE, name, 0))


@contextlib.contextmanager
def bundle_lock(bundle_dir: Path) -> Iterator[None]:
    """Acquire per-bundle cross-process POSIX flock (.bundle.lock). Never nest locks on the same thread."""
    if _lock_depth("catalog_depth") > 0:
        raise RuntimeError("Lock hierarchy violation: cannot acquire bundle_lock while holding catalog_lock")
    if _lock_depth("bundle_depth") > 0:
        raise RuntimeError("Lock hierarchy violation: bundle_lock is non-reentrant on the same thread")
    bundle_dir.mkdir(parents=True, exist_ok=True)
    lock_path = bundle_dir / ".bundle.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        acquired = True
        _LOCK_STATE.bundle_depth = _lock_depth("bundle_depth") + 1
        yield
    finally:
        try:
            if acquired:
                _LOCK_STATE.bundle_depth = max(0, _lock_depth("bundle_depth") - 1)
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


@contextlib.contextmanager
def catalog_lock(reports_root: Path) -> Iterator[None]:
    """Acquire shelf-wide cross-process POSIX flock (.catalog.lock). Never nest locks on the same thread."""
    if _lock_depth("bundle_depth") > 0:
        raise RuntimeError("Lock hierarchy violation: release bundle_lock before acquiring catalog_lock")
    if _lock_depth("catalog_depth") > 0:
        raise RuntimeError("Lock hierarchy violation: catalog_lock is non-reentrant on the same thread")
    reports_root.mkdir(parents=True, exist_ok=True)
    lock_path = reports_root / ".catalog.lock"
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        acquired = True
        _LOCK_STATE.catalog_depth = _lock_depth("catalog_depth") + 1
        yield
    finally:
        try:
            if acquired:
                _LOCK_STATE.catalog_depth = max(0, _lock_depth("catalog_depth") - 1)
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        finally:
            fh.close()


def ensure_vendor_mermaid(paths: Dict[str, Any]) -> Optional[Path]:
    """Ensure shelf-root shared `_vendor/mermaid.min.js` exists by copying cached verified IIFE bundle."""
    root: Path = paths["reports_root"]
    vendor_dst = root / "_vendor" / "mermaid.min.js"
    if vendor_dst.is_file() and vendor_dst.stat().st_size > 0:
        return vendor_dst
    src: Optional[Path] = paths.get("mermaid_js")
    if src is not None and Path(src).is_file():
        vendor_dst.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=".mermaid.", suffix=".tmp", dir=str(vendor_dst.parent))
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(Path(src).read_bytes())
                fh.flush()
                os.fsync(fh.fileno())
            os.chmod(tmp_name, 0o644)
            os.replace(tmp_name, vendor_dst)
            return vendor_dst
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    return None


def validate_bundle_id(bundle_id: str, reports_root: Path) -> Optional[Path]:
    if not isinstance(bundle_id, str) or not BUNDLE_ID_RE.match(bundle_id):
        return None
    if ".." in bundle_id.split("/"):
        return None
    root_res = reports_root.resolve()
    cand = (root_res / bundle_id).resolve()
    try:
        cand.relative_to(root_res)
    except ValueError:
        return None
    return cand


def _compact_home(path_str: str) -> str:
    home = str(Path.home())
    if path_str == home:
        return "~"
    if path_str.startswith(home + "/"):
        return "~/" + path_str[len(home) + 1 :]
    return path_str


def _git_root(cwd: Path) -> str:
    try:
        out = subprocess.check_output(
            ["git", "-C", str(cwd), "rev-parse", "--show-toplevel"],
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=1.5,
        ).strip()
        if out:
            return out
    except Exception:
        pass
    return str(cwd.resolve())


# ==============================================================================
# 1. Pure-Python Image Probing (Zero Pillow) + Optional Pillow WebP Thumbnails
# ==============================================================================
def detect_image_meta(raw: bytes) -> Optional[Tuple[str, str, int, int]]:
    """Validate PNG/JPEG/WebP magic bytes and return (mime, ext, width, height) using pure struct."""
    if not raw or len(raw) < 12:
        return None
    if raw[:8] == b"\x89PNG\r\n\x1a\n" and len(raw) >= 24:
        w, h = struct.unpack(">II", raw[16:24])
        return ("image/png", ".png", int(w), int(h))
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        w, h = 0, 0
        if len(raw) >= 30 and raw[12:16] == b"VP8X":
            w = 1 + int.from_bytes(raw[24:27], "little")
            h = 1 + int.from_bytes(raw[27:30], "little")
        elif len(raw) >= 30 and raw[12:16] == b"VP8 " and raw[23:26] == b"\x9d\x01\x2a":
            w, h = struct.unpack("<HH", raw[26:30])
            w &= 0x3FFF
            h &= 0x3FFF
        elif len(raw) >= 25 and raw[12:16] == b"VP8L" and raw[20] == 0x2F:
            bits = struct.unpack("<I", raw[21:25])[0]
            w = (bits & 0x3FFF) + 1
            h = ((bits >> 14) & 0x3FFF) + 1
        return ("image/webp", ".webp", int(w), int(h))
    if raw[:3] == b"\xff\xd8\xff":
        w, h = 0, 0
        idx = 2
        n = len(raw)
        while idx + 4 <= n:
            if raw[idx] != 0xFF:
                idx += 1
                continue
            while idx < n and raw[idx] == 0xFF:
                idx += 1
            if idx >= n:
                break
            marker = raw[idx]
            idx += 1
            if marker in (0xD8, 0xD9, 0x01) or (0xD0 <= marker <= 0xD7):
                continue
            if idx + 2 > n:
                break
            seg_len = struct.unpack(">H", raw[idx : idx + 2])[0]
            if seg_len < 2 or idx + seg_len > n:
                break
            if (
                marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF)
                and seg_len >= 7
            ):
                h, w = struct.unpack(">HH", raw[idx + 3 : idx + 7])
                break
            idx += seg_len
        return ("image/jpeg", ".jpg", int(w), int(h))
    return None


def probe_image_dims(img_path: Path) -> Tuple[int, int]:
    """Return (width, height) using pure-Python struct probing (zero Pillow or OS tool deps)."""
    try:
        with img_path.open("rb") as fh:
            head = fh.read(65536)
        meta = detect_image_meta(head)
        if meta is not None:
            return meta[2], meta[3]
    except OSError:
        pass
    if PILImage is not None:
        try:
            with PILImage.open(img_path) as im:
                return int(im.width), int(im.height)
        except Exception:
            pass
    return 0, 0


def encode_image_thumbnail(img_path: Path, max_px: int) -> Tuple[str, Optional[str]]:
    """Return (sha256_12, data_uri_or_none). Uses Pillow WebP when available, relative-link fallback otherwise."""
    raw = img_path.read_bytes()
    key = sha256_bytes(raw)[:12]
    ext = img_path.suffix.lower()
    if ext == ".svg":
        # Safe data URI for <img src> (never inline scriptable <svg>)
        b64 = base64.b64encode(raw).decode("ascii")
        return key, f"data:image/svg+xml;base64,{b64}"

    if PILImage is not None:
        try:
            with PILImage.open(io.BytesIO(raw)) as im:
                if im.mode not in ("RGB", "RGBA"):
                    im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
                im.thumbnail((max_px, max_px), PILImage.Resampling.LANCZOS)
                buf = io.BytesIO()
                im.save(buf, format="WEBP", quality=80, method=4)
                b64 = base64.b64encode(buf.getvalue()).decode("ascii")
                return key, f"data:image/webp;base64,{b64}"
        except Exception:
            pass

    # Graceful relative-link fallback when Pillow is absent (never shells out to OS-specific tools)
    return key, None


# ==============================================================================
# 2. Pure-Stdlib Frontmatter, Viz Blocks, Decision & Details Extractor
# ==============================================================================
def _parse_attrs(attr_str: str) -> Dict[str, str]:
    out: Dict[str, str] = {}
    for m in re.finditer(r'([a-zA-Z0-9_-]+)="([^"]*)"', attr_str):
        out[m.group(1)] = m.group(2)
    return out


def parse_frontmatter(raw_md: str) -> Tuple[Dict[str, Any], str]:
    text = raw_md.replace("\r\n", "\n")
    fm: Dict[str, Any] = {
        "schema": SCHEMA_REPORT,
        "title": "",
        "status": "reviewing",
        "base_v": None,
        "tldr": [],
        "metrics": [],
    }
    m = re.match(r"^---\n([\s\S]*?)\n---\n?([\s\S]*)$", text)
    if not m:
        return fm, text.strip()
    fm_text, body = m.group(1), m.group(2).strip()
    list_key: Optional[str] = None
    for raw_line in fm_text.split("\n"):
        line = raw_line.rstrip()
        if not line.strip() or line.strip().startswith("#"):
            continue
        if re.match(r"^\s*-\s+", line) and list_key:
            item = re.sub(r"^\s*-\s+", "", line).strip()
            if list_key == "tldr":
                fm["tldr"].append(item.strip('"').strip("'"))
            elif list_key == "metrics" and item.startswith("{") and item.endswith("}"):
                obj: Dict[str, str] = {}
                for pair in item[1:-1].split(","):
                    if ":" in pair:
                        k, v = pair.split(":", 1)
                        obj[k.strip()] = v.strip().strip('"').strip("'")
                if obj:
                    fm["metrics"].append(obj)
            continue
        kv = re.match(r"^([a-zA-Z0-9_]+):\s*(.*)$", line)
        if kv:
            k, v = kv.group(1), kv.group(2).strip()
            if not v:
                list_key = k
            else:
                list_key = None
                if v in ("null", "~", "None"):
                    fm[k] = None
                else:
                    fm[k] = v.strip('"').strip("'")
    return fm, body


def _render_viz_bars_html(title: str, lines: List[str]) -> str:
    rows_html: List[str] = []
    for raw in lines:
        s = raw.strip()
        if not s:
            continue
        parts = [p.strip() for p in s.split("|")]
        if len(parts) < 3:
            continue
        label, val = parts[0], parts[1]
        try:
            pct = max(2.0, min(100.0, float(parts[2].rstrip("%"))))
        except ValueError:
            pct = 10.0
        tone = parts[3] if len(parts) >= 4 else "ok"
        if tone not in ("ok", "warn", "danger", "neutral"):
            tone = "ok"
        rows_html.append(
            f'<div class="viz-bar-row">'
            f'<span class="viz-bar-label" title="{html_lib.escape(label)}">{html_lib.escape(label)}</span>'
            f'<div class="viz-bar-track" aria-hidden="true">'
            f'<div class="viz-bar-fill {tone}" style="width:{pct:.1f}%;"></div>'
            f"</div>"
            f'<span class="viz-bar-val">{html_lib.escape(val)}</span>'
            f"</div>"
        )
    if not rows_html:
        raw_txt = html_lib.escape("\n".join(lines))
        return f'<pre class="code-pre"><code>{raw_txt}</code></pre>'
    head = f'<div class="viz-title">{html_lib.escape(title)}</div>' if title else ""
    return f'<div class="viz-panel">{head}<div class="viz-bars-list">{"".join(rows_html)}</div></div>'


def _render_viz_flow_html(title: str, lines: List[str]) -> str:
    raw = " ".join(l.strip() for l in lines if l.strip())
    chunks = [c.strip() for c in re.split(r"\s*->\s*", raw) if c.strip()]
    if not chunks:
        return f'<pre class="code-pre"><code>{html_lib.escape(raw)}</code></pre>'
    steps_html: List[str] = []
    for idx, ch in enumerate(chunks):
        m = re.match(r"^\[([^\]]+)\]\s*(.*)$", ch)
        node, desc = (m.group(1).strip(), m.group(2).strip()) if m else (ch, "")
        arrow = "→" if idx < len(chunks) - 1 else "✓"
        esc_node = html_lib.escape(node)
        node_html = re.sub(r"([/:_])", r"\1<wbr>", esc_node)
        node_html = re.sub(r"(\.[A-Za-z0-9]+)\b", r"<wbr>\1", node_html)
        steps_html.append(
            f'<div class="viz-flow-step">'
            f'<div class="viz-flow-head">'
            f'<span class="viz-flow-node">{node_html}</span>'
            f'<span class="viz-flow-step-num">{arrow}</span>'
            f"</div>"
            f'<span class="viz-flow-desc">{html_lib.escape(desc)}</span>'
            f"</div>"
        )
    head = f'<div class="viz-title">{html_lib.escape(title)}</div>' if title else ""
    return f'<div class="viz-panel">{head}<div class="viz-flow-track">{"".join(steps_html)}</div></div>'


def _render_viz_compare_html(title: str, lines: List[str]) -> str:
    cols: List[Dict[str, Any]] = []
    cur: Optional[Dict[str, Any]] = None
    for raw in lines:
        t = raw.strip()
        if not t:
            continue
        if t == "---":
            cur = None
            continue
        if t.startswith("### "):
            hd = t[4:].strip()
            rec = bool(re.search(r"\[(?:Recommended|REC)\]", hd, re.IGNORECASE))
            hd_clean = re.sub(r"\s*\[(?:Recommended|REC)\]\s*", "", hd, flags=re.IGNORECASE)
            cur = {"heading": hd_clean, "rec": rec, "points": []}
            cols.append(cur)
            continue
        if cur is not None and (t.startswith("+ ") or t.startswith("- ")):
            cur["points"].append(("plus" if t[0] == "+" else "minus", t[2:].strip()))
    if not cols:
        return f'<pre class="code-pre"><code>{html_lib.escape(chr(10).join(lines))}</code></pre>'
    cols_html: List[str] = []
    for c in cols:
        rec_cls = " is-rec" if c["rec"] else ""
        rec_lbl = " (Recommended)" if c["rec"] else ""
        pts = "".join(
            f'<li><span class="viz-sign {sg}" aria-hidden="true">{"+" if sg == "plus" else "-"}</span>'
            f"<span>{html_lib.escape(txt)}</span></li>"
            for sg, txt in c["points"]
        )
        cols_html.append(
            f'<div class="viz-compare-col{rec_cls}">'
            f'<div class="viz-compare-head">{html_lib.escape(c["heading"])}{rec_lbl}</div>'
            f'<ul class="viz-compare-list">{pts}</ul>'
            f"</div>"
        )
    head = f'<div class="viz-title">{html_lib.escape(title)}</div>' if title else ""
    return f'<div class="viz-panel">{head}<div class="viz-compare-grid">{"".join(cols_html)}</div></div>'


def _render_viz_ab_html(title: str, mode: str, lines: List[str]) -> str:
    panels: List[Dict[str, Any]] = []
    meta_rows: List[Tuple[str, str]] = []
    cur: Optional[Dict[str, Any]] = None
    in_meta = False
    for raw in lines:
        s = raw.strip()
        if s == "===":
            in_meta = True
            cur = None
            continue
        if in_meta:
            if ":" in s:
                mk, mv = s.split(":", 1)
                if mk.strip() and mv.strip():
                    meta_rows.append((mk.strip(), mv.strip()))
            continue
        if s == "---":
            cur = None
            continue
        if s.startswith("### "):
            cur = {"label": s[4:].strip(), "lines": []}
            panels.append(cur)
            continue
        if cur is not None:
            cur["lines"].append(raw)
    if len(panels) < 2:
        return f'<pre class="code-pre"><code>{html_lib.escape(chr(10).join(lines))}</code></pre>'

    def _fmt_lines(ls: List[str]) -> str:
        out: List[str] = []
        for ln in ls:
            t = ln.strip()
            if not t:
                continue
            esc_t = html_lib.escape(t)
            esc_t = re.sub(r"`([^`]+)`", r"<code>\1</code>", esc_t)
            if t.startswith(("- ", "• ", "* ")):
                out.append(f'<div class="viz-ab-li">· {esc_t[2:].strip()}</div>')
            else:
                out.append(f'<p class="viz-ab-p">{esc_t}</p>')
        return "".join(out) or '<p class="viz-ab-p">(empty)</p>'

    is_side = (mode or "tab").lower() == "side"
    ab_id = "ab-" + sha256_bytes((title + "\n".join(lines)).encode("utf-8"))[:8]
    head = f'<div class="viz-title">{html_lib.escape(title)}</div>' if title else ""
    if is_side:
        cols_h = "".join(
            f'<div class="viz-ab-card {"is-after" if idx == 1 else ""}">'
            f'<div class="viz-ab-badge">{html_lib.escape(p["label"])}</div>'
            f'<div class="viz-ab-body">{_fmt_lines(p["lines"])}</div></div>'
            for idx, p in enumerate(panels[:2])
        )
        body_h = f'<div class="viz-ab-side">{cols_h}</div>'
    else:
        tabs_h = "".join(
            f'<button type="button" class="viz-ab-tab {"is-active" if idx == 0 else ""}" data-ab-group="{ab_id}" data-ab-idx="{idx}">{html_lib.escape(p["label"])}</button>'
            for idx, p in enumerate(panels[:2])
        )
        panes_h = "".join(
            f'<div class="viz-ab-pane {"is-active" if idx == 0 else ""}" data-ab-pane="{ab_id}" data-ab-idx="{idx}">{_fmt_lines(p["lines"])}</div>'
            for idx, p in enumerate(panels[:2])
        )
        body_h = f'<div class="viz-ab-bar" role="tablist">{tabs_h}</div><div class="viz-ab-stage">{panes_h}</div>'
    meta_h = ""
    if meta_rows:
        m_items = "".join(
            f'<div class="viz-ab-meta-row"><span class="viz-ab-meta-k">{html_lib.escape(k)}</span><span class="viz-ab-meta-v">{html_lib.escape(v)}</span></div>'
            for k, v in meta_rows
        )
        meta_h = f'<div class="viz-ab-meta">{m_items}</div>'
    return f'<div class="viz-panel viz-ab" data-ab-id="{ab_id}">{head}{body_h}{meta_h}</div>'


def _render_details_html(title: str, inner_lines: List[str]) -> str:
    prose_blocks: List[str] = []
    cur_para: List[str] = []
    code_lines: List[str] = []
    in_code = False
    for ln in inner_lines:
        if ln.strip().startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            code_lines.append(ln)
        elif ln.strip():
            cur_para.append(ln.strip())
        elif cur_para:
            prose_blocks.append(
                '<p class="prose-para">' + "<br>".join(html_lib.escape(x) for x in cur_para) + "</p>"
            )
            cur_para = []
    if cur_para:
        prose_blocks.append(
            '<p class="prose-para">' + "<br>".join(html_lib.escape(x) for x in cur_para) + "</p>"
        )
    body_parts: List[str] = list(prose_blocks)
    if code_lines:
        body_parts.append(
            '<pre class="code-pre"><code>' + html_lib.escape("\n".join(code_lines)) + "</code></pre>"
        )
    return (
        f'<details class="evidence-drawer">'
        f"<summary>{html_lib.escape(title)}</summary>"
        f'<div class="evidence-body">{"".join(body_parts)}</div>'
        f"</details>"
    )


def _validate_viz_ab_lines(title: str, lines: List[str]) -> Optional[str]:
    panels: List[List[str]] = []
    cur: Optional[List[str]] = None
    in_meta = False
    meta_rows = 0
    for raw in lines:
        s = raw.strip()
        if s == "===":
            in_meta = True
            cur = None
            continue
        if in_meta:
            if ":" in s and s.split(":", 1)[0].strip() and s.split(":", 1)[1].strip():
                meta_rows += 1
            continue
        if s == "---":
            cur = None
            continue
        if s.startswith("### "):
            cur = []
            panels.append(cur)
            continue
        if cur is not None and s:
            cur.append(s)
    if len(panels) < 2 or not panels[0] or not panels[1]:
        return f"viz-ab '{title or 'untitled'}' requires at least 2 non-empty comparison panes."
    if in_meta and meta_rows == 0:
        return f"viz-ab '{title or 'untitled'}' has empty '===' metadata section."
    return None


def preprocess_markdown(raw_md: str) -> Dict[str, Any]:
    """Extract frontmatter, cockpit viz, decisions, and details into trusted slots."""
    fm, body = parse_frontmatter(raw_md)
    lines = body.split("\n")

    cockpit_viz_html: List[str] = []
    decisions: List[Dict[str, Any]] = []
    slots: Dict[str, str] = {}
    strict_issues: List[str] = []
    cleaned_lines: List[str] = []
    in_spec = False
    slot_idx = 0
    slot_nonce = secrets.token_hex(12)
    prose_chars = 0
    h1_title = ""

    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]

        # 1. Fenced viz blocks: ```viz-bars|flow|compare|ab
        vm = re.match(r"^```viz-(bars|flow|compare|ab)(?:\s+(.*))?\s*$", line)
        if vm:
            vtype = vm.group(1)
            vattrs = _parse_attrs(vm.group(2) or "")
            vtitle = vattrs.get("title", "")
            vmode = vattrs.get("mode", "tab")
            buf: List[str] = []
            i += 1
            while i < n and lines[i].strip() != "```":
                buf.append(lines[i])
                i += 1
            if vtype == "bars":
                rendered = _render_viz_bars_html(vtitle, buf)
            elif vtype == "flow":
                rendered = _render_viz_flow_html(vtitle, buf)
            elif vtype == "ab":
                ab_err = _validate_viz_ab_lines(vtitle, buf)
                if ab_err:
                    strict_issues.append(ab_err)
                rendered = _render_viz_ab_html(vtitle, vmode, buf)
            else:
                rendered = _render_viz_compare_html(vtitle, buf)
            if not in_spec:
                cockpit_viz_html.append(rendered)
            else:
                slot_idx += 1
                token = f"ARSLOT_{slot_nonce}_{slot_idx:04d}_X"
                slots[token] = rendered
                cleaned_lines.extend(["", token, ""])
            i += 1
            continue

        # 1b. Standard fenced code blocks (``` or ~~~): copy verbatim
        cfm = re.match(r"^\s*(`{3,}|~{3,})", line)
        if cfm:
            fence_char = cfm.group(1)[0]
            fence_len = len(cfm.group(1))
            cleaned_lines.append(line)
            i += 1
            while i < n:
                cleaned_lines.append(lines[i])
                if re.match(rf"^\s*{re.escape(fence_char)}{{{fence_len},}}\s*$", lines[i]):
                    i += 1
                    break
                i += 1
            continue

        # 2. :::decision{...} ... :::
        dm = re.match(r"^:::decision\{(.+)\}\s*$", line)
        if dm:
            attrs = _parse_attrs(dm.group(1))
            note_buf: List[str] = []
            i += 1
            while i < n and lines[i].strip() != ":::":
                note_buf.append(lines[i])
                i += 1
            opts: List[Dict[str, str]] = []
            for pair in (attrs.get("options") or "").split("|"):
                if not pair.strip():
                    continue
                if ":" in pair:
                    ov, ol = pair.split(":", 1)
                    opts.append({"value": ov.strip(), "label": ol.strip()})
                else:
                    opts.append({"value": pair.strip(), "label": pair.strip()})
            dec_id = attrs.get("id") or f"dec-{len(decisions) + 1}"
            decisions.append({
                "id": dec_id,
                "title": attrs.get("title") or "Decision",
                "options": opts,
                "default": attrs.get("default") or (opts[0]["value"] if opts else ""),
                "ref": attrs.get("ref") or "",
                "note": "\n".join(note_buf).strip(),
            })
            i += 1
            continue

        # 3. :::details{...} ... :::
        detm = re.match(r"^:::details\{(.+)\}\s*$", line)
        if detm:
            attrs = _parse_attrs(detm.group(1))
            inner: List[str] = []
            i += 1
            while i < n and lines[i].strip() != ":::":
                inner.append(lines[i])
                i += 1
            slot_idx += 1
            token = f"ARSLOT_{slot_nonce}_{slot_idx:04d}_X"
            slots[token] = _render_details_html(attrs.get("title") or "Details", inner)
            cleaned_lines.extend(["", token, ""])
            prose_chars += sum(len(x.strip()) for x in inner if not x.strip().startswith("```"))
            i += 1
            continue

        # 4. H1 title capture (fallback if frontmatter title empty)
        h1m = re.match(r"^#\s+(.+)$", line)
        if h1m and not h1_title:
            h1_title = re.sub(r"\s*\{#[a-zA-Z0-9_-]+\}\s*$", "", h1m.group(1)).strip()
            i += 1
            continue

        if re.match(r"^##\s+", line):
            in_spec = True

        if line.strip() and not line.strip().startswith("```"):
            prose_chars += len(line.strip())
        cleaned_lines.append(line)
        i += 1

    if not fm["title"]:
        fm["title"] = h1_title or "Untitled Report"

    return {
        "frontmatter": fm,
        "cockpit_viz_html": cockpit_viz_html,
        "decisions": decisions,
        "slots": slots,
        "strict_issues": strict_issues,
        "clean_md": "\n".join(cleaned_lines).strip() + "\n",
        "prose_chars": prose_chars,
        "abridgement_warning": bool(decisions and prose_chars < 500),
    }


_CONFINED_IMG_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".svg"}
_COMPILER_BLOCKED_SEGMENTS = frozenset({
    ".ssh", ".gnupg", ".aws", ".config", ".kube", ".git-credentials",
})
_FENCED_CODE_STRIP_RE = re.compile(r"(?m)^([ \t]*)(`{3,}|~{3,})[^\n]*\n[\s\S]*?^\1\2[ \t]*$")
_INLINE_CODE_STRIP_RE = re.compile(r"`[^`\n]+`")


def _iter_markdown_image_refs(raw_md: str) -> List[str]:
    """Extract local Markdown image refs outside fenced/inline code spans."""
    stripped = _FENCED_CODE_STRIP_RE.sub("", raw_md or "")
    stripped = _INLINE_CODE_STRIP_RE.sub("", stripped)
    refs: List[str] = []
    for m in re.finditer(r"!\[[^\]]*\]\(([^)]+)\)", stripped):
        ref = m.group(1).strip()
        if ref:
            refs.append(ref)
    return refs


def _resolve_confined_image(
    base_dir: Path,
    raw_ref: str,
    *,
    blocked_segments: Optional[set[str]] = None,
) -> Optional[Path]:
    """Strictly confine local Markdown image resolution inside base_dir and allowed image extensions."""
    if not raw_ref or "\x00" in raw_ref:
        return None
    s = raw_ref.strip()
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", s):
        return None
    clean = s.split("#", 1)[0].split("?", 1)[0]
    unquoted = urllib.parse.unquote(clean)
    if not unquoted or "\x00" in unquoted or unquoted.startswith(("/", "~", "\\")):
        return None
    base_res = base_dir.expanduser().resolve()
    try:
        resolved = (base_res / unquoted).resolve()
        resolved.relative_to(base_res)
    except (OSError, ValueError):
        return None
    eff_blocked = _COMPILER_BLOCKED_SEGMENTS if not blocked_segments else (_COMPILER_BLOCKED_SEGMENTS | set(blocked_segments))
    if any(seg in eff_blocked for seg in resolved.parts):
        return None
    if resolved.suffix.lower() not in _CONFINED_IMG_EXTS:
        return None
    try:
        if not resolved.is_file():
            return None
    except OSError:
        return None
    return resolved


def _audit_version_images(
    clean_md: str,
    version_dir: Path,
    bundle_id: str,
    vnum: int,
    *,
    blocked_segments: Optional[set[str]] = None,
) -> List[str]:
    """Deterministic image audit: confinement, missing file, 0-byte, magic-bytes mismatch, and duplicate SHA-256."""
    issues: List[str] = []
    seen_sha: Dict[str, str] = {}
    for ref in _iter_markdown_image_refs(clean_md):
        if ref.startswith(("http://", "https://", "data:", "blob:")):
            continue
        local_img = _resolve_confined_image(version_dir, ref, blocked_segments=blocked_segments)
        if local_img is None:
            cand_name = Path(urllib.parse.unquote(ref.split("#", 1)[0].split("?", 1)[0])).name
            if cand_name and "/" not in cand_name and "\\" not in cand_name:
                local_img = _resolve_confined_image(version_dir / "assets", cand_name, blocked_segments=blocked_segments)
        if local_img is None:
            issues.append(f"[WARN] {bundle_id} v{vnum}: missing local image (or disallowed path) '{ref}'")
            continue
        raw = local_img.read_bytes()
        if len(raw) == 0:
            issues.append(f"[WARN] {bundle_id} v{vnum}: 0-byte empty image '{ref}'")
            continue
        ext = local_img.suffix.lower()
        if ext == ".svg":
            if b"<svg" not in raw[:1024].lower():
                issues.append(f"[WARN] {bundle_id} v{vnum}: invalid SVG header in '{ref}'")
        elif detect_image_meta(raw) is None:
            issues.append(f"[WARN] {bundle_id} v{vnum}: invalid image magic bytes in '{ref}'")
        digest = sha256_bytes(raw)
        if digest in seen_sha:
            issues.append(
                f"[WARN] {bundle_id} v{vnum}: duplicate image SHA-256 ({digest[:10]}) reused by '{ref}' and '{seen_sha[digest]}'"
            )
        else:
            seen_sha[digest] = ref
    return issues


def compile_report_body(
    *,
    clean_md: str,
    slots: Dict[str, str],
    version_dir: Path,
    version_num: int,
    asset_pool: Dict[str, str],
    qlmd_bin: Optional[Path] = None,
    blocked_segments: Optional[set[str]] = None,
) -> Tuple[str, List[Dict[str, Any]], bool]:
    """Compile clean Markdown -> sanitized HTML + AST headings + Mermaid detection + bound media figures."""
    all_slots = dict(slots)
    mermaid_idx = 0
    mermaid_nonce = secrets.token_hex(12)

    def _stash_mermaid(m: re.Match) -> str:
        nonlocal mermaid_idx
        mermaid_idx += 1
        tok = f"ARMRM_{mermaid_nonce}_{mermaid_idx:04d}_X"
        all_slots[tok] = f'<div class="mermaid">\n{html_lib.escape(m.group(4), quote=True)}\n</div>'
        return f"{m.group(1)}\n\n{tok}\n\n"

    stashed_md = MERMAID_FENCE_RE.sub(_stash_mermaid, clean_md)
    has_mermaid = mermaid_idx > 0

    body_html, headings = compile_markdown(
        stashed_md,
        report_mode=True,
        slots=all_slots,
        qlmd_bin=qlmd_bin,
    )

    img_matches = list(IMG_TAG_RE.finditer(body_html))
    max_px = THUMB_CIRCUIT_PX if len(img_matches) > THUMB_CIRCUIT_COUNT else THUMB_MAX_PX

    def _rewrite_img(m: re.Match) -> str:
        pre_attrs, _q, src, post_attrs = m.group(1), m.group(2), m.group(3).strip(), m.group(4)
        alt_m = re.search(r'alt=(["\'])([^"\']*)\1', pre_attrs + " " + post_attrs, re.IGNORECASE)
        alt_txt = alt_m.group(2) if alt_m else "Visual Artifact"
        if src.startswith(("http://", "https://", "data:")):
            return (
                f'<figure class="media-figure"><button type="button" class="media-thumb-btn" '
                f'data-open-lightbox="{html_lib.escape(src)}" data-lightbox-title="{html_lib.escape(alt_txt)}">'
                f'<div class="media-img-wrap"><img src="{html_lib.escape(src)}" alt="{html_lib.escape(alt_txt)}" loading="lazy"></div>'
                f'<figcaption class="media-caption"><strong>{html_lib.escape(alt_txt)}</strong>'
                f"<span>Click to open lightbox and annotate</span></figcaption></button></figure>"
            )
        rel_clean = urllib.parse.unquote(src.split("#", 1)[0].split("?", 1)[0])
        local_img = _resolve_confined_image(version_dir, src, blocked_segments=blocked_segments)
        if local_img is None:
            cand_name = Path(rel_clean).name
            if cand_name and "/" not in cand_name and "\\" not in cand_name:
                local_img = _resolve_confined_image(version_dir / "assets", cand_name, blocked_segments=blocked_segments)
        if local_img is not None:
            key, data_uri = encode_image_thumbnail(local_img, max_px=max_px)
            iw, ih = probe_image_dims(local_img)
            dim_attrs = f' width="{iw}" height="{ih}"' if iw > 0 and ih > 0 else ""
            if data_uri is not None and key not in asset_pool:
                asset_pool[key] = data_uri
            rel_from_bundle = f"./v{version_num}/assets/{local_img.name}"
            if local_img.parent.name != "assets":
                rel_from_bundle = f"./v{version_num}/{rel_clean}"
            src_attr = "" if data_uri is not None else f' src="{html_lib.escape(rel_from_bundle)}"'
            return (
                f'<figure class="media-figure"><button type="button" class="media-thumb-btn" '
                f'data-asset-key="{key}" data-local-src="{html_lib.escape(rel_from_bundle)}" '
                f'data-lightbox-title="{html_lib.escape(alt_txt)}">'
                f'<div class="media-img-wrap"><img{src_attr} data-asset-key="{key}" data-local-src="{html_lib.escape(rel_from_bundle)}" '
                f'alt="{html_lib.escape(alt_txt)}"{dim_attrs} decoding="async"></div>'
                f'<figcaption class="media-caption"><strong>{html_lib.escape(alt_txt)}</strong>'
                f"<span>Click to zoom and annotate with pin, box, or pen</span></figcaption></button></figure>"
            )
        return m.group(0)

    body_html = IMG_TAG_RE.sub(_rewrite_img, body_html)
    return body_html, headings, has_mermaid


# ==============================================================================
# 3. Comments & Patch LWW Event-Sourced Merger (Zero-Collision + Idempotent)
# ==============================================================================
def load_comments(bundle_dir: Path, bundle_id: str) -> Dict[str, Any]:
    cp = bundle_dir / "comments.json"
    if cp.is_file():
        try:
            data = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("schema", SCHEMA_COMMENTS)
                data.setdefault("bundle_id", bundle_id)
                data.setdefault("owner_seq", 1)
                data.setdefault("decisions", {})
                data.setdefault("comments", [])
                data.setdefault("applied_event_uids", [])
                return data
        except Exception:
            pass
    return {
        "schema": SCHEMA_COMMENTS,
        "bundle_id": bundle_id,
        "owner_seq": 1,
        "decisions": {},
        "comments": [],
        "applied_event_uids": [],
    }


def _collect_event_uids(comments_obj: Dict[str, Any]) -> List[str]:
    uids: set[str] = set(str(x) for x in comments_obj.get("applied_event_uids") or [] if x)
    for c in comments_obj.get("comments") or []:
        if c.get("uid"):
            uids.add(str(c["uid"]))
        for ev in c.get("events") or []:
            if ev.get("event_uid"):
                uids.add(str(ev["event_uid"]))
    return sorted(uids)


def _safe_float_pct(val: Any) -> Optional[float]:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    if not (num == num and 0.0 <= num <= 100.0):
        return None
    return round(num, 2)


def _sanitize_pin(pin: Any) -> Optional[Dict[str, Any]]:
    """Strict numeric/schema sanitizer for lightbox image annotations (prevents stored XSS)."""
    if not isinstance(pin, dict):
        return None
    out: Dict[str, Any] = {}
    asset = pin.get("asset")
    if isinstance(asset, str) and asset.strip():
        out["asset"] = asset.strip()[:256]
    px = _safe_float_pct(pin.get("x"))
    py = _safe_float_pct(pin.get("y"))
    if px is not None and py is not None:
        out["x"] = px
        out["y"] = py
    raw_box = pin.get("box")
    if isinstance(raw_box, dict):
        bx = _safe_float_pct(raw_box.get("x"))
        by = _safe_float_pct(raw_box.get("y"))
        bw = _safe_float_pct(raw_box.get("w"))
        bh = _safe_float_pct(raw_box.get("h"))
        if None not in (bx, by, bw, bh):
            out["box"] = {"x": bx, "y": by, "w": bw, "h": bh}
    raw_strokes = pin.get("strokes")
    if isinstance(raw_strokes, list):
        clean_strokes: List[List[List[float]]] = []
        for stroke in raw_strokes[:64]:
            if not isinstance(stroke, list):
                continue
            pts: List[List[float]] = []
            for pt in stroke[:512]:
                if isinstance(pt, (list, tuple)) and len(pt) >= 2:
                    sx = _safe_float_pct(pt[0])
                    sy = _safe_float_pct(pt[1])
                    if sx is not None and sy is not None:
                        pts.append([sx, sy])
            if len(pts) >= 2:
                clean_strokes.append(pts)
        if clean_strokes:
            out["strokes"] = clean_strokes
    return out or None


def _sanitize_comment_record(pc: Dict[str, Any]) -> Dict[str, Any]:
    """Sanitize untrusted comment fields (version, pin geometry) before persistence."""
    c = json.loads(json.dumps(pc))
    try:
        v = int(c.get("version") or 1)
        c["version"] = v if v >= 1 else 1
    except (TypeError, ValueError):
        c["version"] = 1
    if "pin" in c:
        clean_pin = _sanitize_pin(c.get("pin"))
        if clean_pin is not None:
            c["pin"] = clean_pin
        else:
            c.pop("pin", None)
    return c


def _short_id_num(sid: Any) -> int:
    m = re.match(r"^#(\d+)$", str(sid or "").strip())
    return int(m.group(1)) if m else 0


def merge_comments_patch(base: Dict[str, Any], patch: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    """Deterministically merge patch into base by immutable uid & event_uid (idempotent, collision-safe)."""
    merged = json.loads(json.dumps(base))
    added_events = 0

    if isinstance(patch.get("decisions"), dict):
        merged.setdefault("decisions", {}).update(patch["decisions"])

    applied_set = set(_collect_event_uids(merged))
    for eu in patch.get("applied_event_uids") or []:
        if eu:
            applied_set.add(str(eu))

    by_uid: Dict[str, Dict[str, Any]] = {}
    used_short_ids: set[str] = set()
    max_sid_num = 0
    for c in merged.get("comments") or []:
        if c.get("uid"):
            by_uid[str(c["uid"])] = c
            sid = str(c.get("short_id") or "").strip()
            if sid:
                used_short_ids.add(sid)
                max_sid_num = max(max_sid_num, _short_id_num(sid))

    next_seq = max(int(merged.get("owner_seq") or 1), max_sid_num + 1)

    for pc in patch.get("comments") or []:
        if not isinstance(pc, dict):
            continue
        uid = str(pc.get("uid") or "").strip()
        if not uid:
            continue
        clean_pc = _sanitize_comment_record(pc)
        if uid not in by_uid:
            req_sid = str(clean_pc.get("short_id") or "").strip()
            if not req_sid or req_sid in used_short_ids:
                req_sid = f"#{next_seq}"
                clean_pc["short_id"] = req_sid
            used_short_ids.add(req_sid)
            max_sid_num = max(max_sid_num, _short_id_num(req_sid))
            next_seq = max(next_seq, max_sid_num + 1)
            for ev in clean_pc.get("events") or []:
                if isinstance(ev, dict) and ev.get("event_uid"):
                    applied_set.add(str(ev["event_uid"]))
            applied_set.add(uid)
            by_uid[uid] = clean_pc
            added_events += max(1, len(clean_pc.get("events") or []))
            continue

        target = by_uid[uid]
        seen_keys = {
            (ev.get("event_uid") or "", ev.get("ts") or "", ev.get("state") or "", ev.get("actor") or "", ev.get("note") or "")
            for ev in target.get("events") or []
        }
        seen_euids = {str(ev["event_uid"]) for ev in target.get("events") or [] if ev.get("event_uid")}
        for ev in clean_pc.get("events") or []:
            if not isinstance(ev, dict):
                continue
            euid = str(ev.get("event_uid") or "")
            if euid and euid in seen_euids:
                continue
            key = (euid, ev.get("ts") or "", ev.get("state") or "", ev.get("actor") or "", ev.get("note") or "")
            if key in seen_keys:
                continue
            target.setdefault("events", []).append(ev)
            seen_keys.add(key)
            if euid:
                seen_euids.add(euid)
                applied_set.add(euid)
            added_events += 1
        target["events"].sort(key=lambda e: str(e.get("ts") or ""))
        if isinstance(clean_pc.get("attachments"), list) and clean_pc["attachments"]:
            cur_atts = list(target.get("attachments") or [])
            seen_att = {str(a.get("id") or a.get("path") or "") for a in cur_atts if isinstance(a, dict)}
            for a in clean_pc["attachments"]:
                if not isinstance(a, dict):
                    continue
                ak = str(a.get("id") or a.get("path") or "")
                if ak and ak not in seen_att:
                    cur_atts.append(a)
                    seen_att.add(ak)
            target["attachments"] = cur_atts

    merged["owner_seq"] = max(next_seq, int(merged.get("owner_seq") or 1), int(patch.get("owner_seq") or 1))
    merged["comments"] = list(by_uid.values())
    del_uids = set(str(x) for x in merged.get("deleted_comment_uids") or [] if x)
    for du in patch.get("deleted_comment_uids") or []:
        if du:
            del_uids.add(str(du))
    if del_uids:
        before_n = len(merged["comments"])
        merged["comments"] = [c for c in merged["comments"] if str(c.get("uid") or "") not in del_uids]
        if len(merged["comments"]) != before_n:
            added_events += before_n - len(merged["comments"])
        merged["deleted_comment_uids"] = sorted(del_uids)

    del_mark_uids = set(str(x) for x in merged.get("deleted_mark_uids") or [] if x)
    for dmu in patch.get("deleted_mark_uids") or []:
        if dmu:
            del_mark_uids.add(str(dmu))
    if isinstance(patch.get("marks"), list):
        marks_by_id: Dict[str, Dict[str, Any]] = {}
        order_ids: List[str] = []
        for mk in merged.get("marks") or []:
            if isinstance(mk, dict) and mk.get("id"):
                mid = str(mk["id"])
                if mid not in del_mark_uids:
                    marks_by_id[mid] = mk
                    order_ids.append(mid)
        for mk in patch["marks"]:
            if isinstance(mk, dict) and mk.get("id"):
                mid = str(mk["id"])
                if mid in del_mark_uids:
                    continue
                if mid not in marks_by_id:
                    order_ids.append(mid)
                marks_by_id[mid] = mk
        merged["marks"] = [marks_by_id[mid] for mid in order_ids if mid in marks_by_id]
    if del_mark_uids:
        merged["deleted_mark_uids"] = sorted(del_mark_uids)

    merged["rev"] = int(merged.get("rev") or 0) + 1
    merged["applied_event_uids"] = sorted(applied_set)
    return merged, added_events


def ingest_downloads_patches(
    paths: Dict[str, Any],
    target_bundle_id: Optional[str] = None,
    *,
    hooks: Optional[BridgeHooks] = None,
) -> Dict[str, Any]:
    """Scan ~/Downloads/__ar_patch__*.json (plus hook globs), validate, replay chronologically, unlink consumed."""
    dl_dir: Path = paths["downloads_dir"]
    reports_root: Path = paths["reports_root"]
    bad_dir: Path = paths["bad_patches_dir"]
    summary: Dict[str, Any] = {"ingested_files": 0, "updated_bundles": [], "quarantined": [], "skipped": 0}
    if not dl_dir.is_dir():
        return summary

    accepted_schemas = {SCHEMA_PATCH}
    globs = ["__ar_patch__*.json"]
    if hooks is not None:
        accepted_schemas.update(getattr(hooks, "accepted_patch_schemas", ()) or ())
        for g in getattr(hooks, "patch_globs", ()) or ():
            if g and g not in globs:
                globs.append(g)

    candidates: List[Tuple[int, float, Path, Dict[str, Any]]] = []
    seen_files: set[Path] = set()
    now_ts = time.time()

    matched_paths: List[Path] = []
    for pattern in globs:
        for p in sorted(dl_dir.glob(pattern)):
            if p not in seen_files:
                seen_files.add(p)
                matched_paths.append(p)

    for p in matched_paths:
        if not p.is_file():
            continue
        if p.name.endswith((".crdownload", ".part")):
            summary["skipped"] += 1
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        if st.st_size > MAX_PATCH_BYTES:
            bad_dir.mkdir(parents=True, exist_ok=True)
            dest = bad_dir / f"{int(now_ts)}_{p.name}"
            shutil.move(str(p), str(dest))
            summary["quarantined"].append(str(dest))
            continue
        try:
            payload = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            if (now_ts - st.st_mtime) > BAD_PATCH_AGE_SEC:
                bad_dir.mkdir(parents=True, exist_ok=True)
                dest = bad_dir / f"{int(now_ts)}_{p.name}"
                shutil.move(str(p), str(dest))
                summary["quarantined"].append(str(dest))
            else:
                summary["skipped"] += 1
            continue

        if not isinstance(payload, dict) or payload.get("schema") not in accepted_schemas:
            bad_dir.mkdir(parents=True, exist_ok=True)
            dest = bad_dir / f"{int(now_ts)}_{p.name}"
            shutil.move(str(p), str(dest))
            summary["quarantined"].append(str(dest))
            continue

        bid = str(payload.get("bundle_id") or "")
        bdir = validate_bundle_id(bid, reports_root)
        if bdir is None:
            bad_dir.mkdir(parents=True, exist_ok=True)
            dest = bad_dir / f"{int(now_ts)}_{p.name}"
            shutil.move(str(p), str(dest))
            summary["quarantined"].append(str(dest))
            continue

        if target_bundle_id and bid != target_bundle_id:
            continue
        if not (bdir / "meta.json").is_file():
            summary["skipped"] += 1
            continue

        exp_ms = int(payload.get("exported_at_ms") or 0)
        candidates.append((exp_ms, st.st_mtime, p, payload))

    candidates.sort(key=lambda item: (item[0], item[1]))
    touched: set[str] = set()

    for _exp_ms, _mtime, p, payload in candidates:
        bid = str(payload["bundle_id"])
        bdir = (reports_root / bid).resolve()
        with bundle_lock(bdir):
            base = load_comments(bdir, bid)
            merged, _added = merge_comments_patch(base, payload)
            atomic_write_json(bdir / "comments.json", merged)

            if payload.get("status") in ("reviewing", "sealed", "voided"):
                meta_p = bdir / "meta.json"
                try:
                    meta = json.loads(meta_p.read_text(encoding="utf-8"))
                    changed = False
                    if meta.get("status") != payload["status"]:
                        meta["status"] = payload["status"]
                        changed = True
                    if payload.get("status") == "voided" and payload.get("void_reason"):
                        meta["void_reason"] = str(payload["void_reason"]).strip()
                        changed = True
                    if changed:
                        atomic_write_json(meta_p, meta)
                except Exception:
                    pass

        try:
            p.unlink()
        except OSError:
            pass
        summary["ingested_files"] += 1
        touched.add(bid)

    summary["updated_bundles"] = sorted(touched)
    return summary


# ==============================================================================
# 4. Shared Inline SVG Icons & HTML Page Compilers (view.html, index.html, /md)
# ==============================================================================
BRAND_LOGO_SVG_HTML = (
    '<svg class="brand-logo" viewBox="0 0 32 32" width="26" height="26" fill="none" aria-hidden="true">'
    '<path d="M8.5 5H17.2C17.2 9.4 20.6 12.8 25 12.8V24.5C25 26.4 23.4 28 21.5 28H8.5C6.6 28 5 26.4 5 24.5V8.5C5 6.6 6.6 5 8.5 5Z" fill="var(--logo-body)"/>'
    '<rect x="9.5" y="15.5" width="11" height="2.4" rx="1.2" fill="var(--logo-line1)"/>'
    '<rect x="9.5" y="20.2" width="7.2" height="2.4" rx="1.2" fill="var(--logo-line2)"/>'
    '<path d="M23.5 2.5C23.9 6.1 25.9 8.1 29.5 8.5C25.9 8.9 23.9 10.9 23.5 14.5C23.1 10.9 21.1 8.9 17.5 8.5C21.1 8.1 23.1 6.1 23.5 2.5Z" fill="var(--logo-spark)"/>'
    "</svg>"
)

BRAND_LOGO_SVG_SM_HTML = BRAND_LOGO_SVG_HTML.replace('width="26" height="26"', 'width="20" height="20"')

_FAVICON_SVG_RAW = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 32 32">'
    "<style>"
    ".b{fill:#1A56DB}.s{fill:#4285F4}.l1{fill:#FFFFFF}.l2{fill:#D3E3FD}"
    "@media(prefers-color-scheme:dark){.b{fill:#A8C7FA}.s{fill:#E8F0FE}.l1{fill:#062E6F}.l2{fill:#0B57D0}}"
    "</style>"
    '<path class="b" d="M8.5 5H17.2C17.2 9.4 20.6 12.8 25 12.8V24.5C25 26.4 23.4 28 21.5 28H8.5C6.6 28 5 26.4 5 24.5V8.5C5 6.6 6.6 5 8.5 5Z"/>'
    '<rect class="l1" x="9.5" y="15.5" width="11" height="2.4" rx="1.2"/>'
    '<rect class="l2" x="9.5" y="20.2" width="7.2" height="2.4" rx="1.2"/>'
    '<path class="s" d="M23.5 2.5C23.9 6.1 25.9 8.1 29.5 8.5C25.9 8.9 23.9 10.9 23.5 14.5C23.1 10.9 21.1 8.9 17.5 8.5C21.1 8.1 23.1 6.1 23.5 2.5Z"/>'
    "</svg>"
)
BRAND_FAVICON_LINK_HTML = f'<link rel="icon" type="image/svg+xml" href="data:image/svg+xml,{urllib.parse.quote(_FAVICON_SVG_RAW)}">'

THEME_SVG_HTML = (
    '<svg class="theme-ico-sun" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<circle cx="12" cy="12" r="4"/><path d="M12 2.5v2M12 19.5v2M4.93 4.93l1.41 1.41M17.66 17.66l1.41 1.41M2.5 12h2M19.5 12h2M4.93 19.07l1.41-1.41M17.66 6.34l1.41-1.41"/></svg>'
    '<svg class="theme-ico-moon" viewBox="0 0 24 24" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M20.2 14.8A8.5 8.5 0 0 1 9.2 3.8a8.5 8.5 0 1 0 11 11Z"/></svg>'
    '<span class="sr-only theme-lbl-sun">Switch to light mode</span><span class="sr-only theme-lbl-moon">Switch to dark mode</span>'
)

SIDEBAR_TOGGLE_SVG_HTML = (
    '<svg viewBox="0 0 20 20" width="16" height="16" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="2.5" y="3.5" width="15" height="13" rx="2.5"/><path d="M7.5 3.5v13"/></svg>'
)

PIN_SVG_HTML = (
    '<svg viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M12.2 3.2l4.6 4.6-1.4 1.4-1.2-.4-2.8 2.8.5 2.4-1.3 1.3-3-3-3.8 3.8M9.4 10.6L5.8 7l1.3-1.3 2.4.5 2.8-2.8-.4-1.2 1.3-1.3"/></svg>'
)

CLOSE_SVG_HTML = (
    '<svg viewBox="0 0 20 20" width="15" height="15" fill="none" stroke="currentColor" stroke-width="1.7" stroke-linecap="round" aria-hidden="true">'
    '<path d="M5.5 5.5l9 9M14.5 5.5l-9 9"/></svg>'
)

CAMERA_SVG_HTML = (
    '<svg viewBox="0 0 20 20" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<path d="M3.5 6.5V5a1.5 1.5 0 0 1 1.5-1.5h1.5M13.5 3.5H15A1.5 1.5 0 0 1 16.5 5v1.5M16.5 13.5V15a1.5 1.5 0 0 1-1.5 1.5h-1.5M6.5 16.5H5A1.5 1.5 0 0 1 3.5 15v-1.5"/>'
    '<circle cx="10" cy="10" r="2.2"/></svg>'
)

IMAGE_SVG_HTML = (
    '<svg viewBox="0 0 20 20" width="13" height="13" fill="none" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">'
    '<rect x="3" y="4" width="14" height="12" rx="2"/><circle cx="7.5" cy="8.2" r="1.2"/><path d="M17 13l-3.8-3.8a1 1 0 0 0-1.4 0L6 15"/></svg>'
)

CHEVRON_SVG_HTML = (
    '<svg class="ui-select-chevron" viewBox="0 0 12 12" fill="none" aria-hidden="true">'
    '<path d="M2.5 4.5L6 8L9.5 4.5" stroke="currentColor" stroke-width="1.5" '
    'stroke-linecap="round" stroke-linejoin="round"/></svg>'
)


_VCACHE_SCHEMA = "vcache-v1"


def _version_cache_key(
    raw_md: str,
    vdir: Path,
    vnum: int,
    *,
    qlmd_bin: Optional[Path],
    redact: bool,
    blocked_segments: set[str],
) -> str:
    h = hashlib.sha256()
    h.update(_VCACHE_SCHEMA.encode("utf-8"))
    h.update(b"\x00")
    h.update(str(vnum).encode("ascii"))
    h.update(b"\x00")
    h.update(b"1" if redact else b"0")
    h.update(b"\x00")
    h.update(str(qlmd_bin or "").encode("utf-8"))
    h.update(b"\x00")
    h.update(",".join(sorted(blocked_segments)).encode("utf-8"))
    h.update(b"\x00")
    h.update(raw_md.encode("utf-8"))
    assets_dir = vdir / "assets"
    if assets_dir.is_dir():
        for p in sorted(assets_dir.rglob("*")):
            if p.is_file() and not p.is_symlink():
                try:
                    st = p.stat()
                    h.update(f"\x00{p.relative_to(vdir).as_posix()}:{st.st_mtime_ns}:{st.st_size}".encode("utf-8"))
                except OSError:
                    pass
    return h.hexdigest()[:32]


def _slim_diff_for_bake(diff_obj: Dict[str, Any]) -> Dict[str, Any]:
    """Strip redundant full old_text/new_text from unchanged diff items before baking into view.html."""
    slim_items: List[Dict[str, Any]] = []
    for it in diff_obj.get("items") or []:
        if it.get("status") == "unchanged":
            slim_items.append({**it, "old_text": "", "new_text": ""})
        else:
            slim_items.append(it)
    return {**diff_obj, "items": slim_items}


def render_bundle_view_html(
    bundle_dir: Path,
    meta: Dict[str, Any],
    comments_obj: Dict[str, Any],
    *,
    qlmd_bin: Optional[Path] = None,
    demo_mode: bool = False,
    paths: Optional[Dict[str, Any]] = None,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
    redact: bool = False,
) -> Tuple[str, List[str]]:
    """Compile latest 3 versions into a self-contained Inset Rounded-Sheet view.html."""
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    eff_blocked = set(getattr(eff_hooks, "extra_blocked_segments", ()) or ())
    tr = get_strings(eff_locale)
    warnings: List[str] = []
    latest_v = int(meta.get("latest") or 1)
    all_v_nums = sorted(
        int(k[1:]) for k in (meta.get("versions") or {}).keys() if k.startswith("v") and k[1:].isdigit()
    )
    embed_v_nums = all_v_nums[-MAX_EMBED_VERSIONS:] if all_v_nums else [latest_v]

    vcache_dir: Optional[Path] = None
    if paths is not None and paths.get("cache_dir"):
        vcache_dir = Path(paths["cache_dir"]) / "vcache"

    asset_pool: Dict[str, str] = {}
    compiled_versions: Dict[str, Dict[str, Any]] = {}
    blocks_ir_by_v: Dict[int, List[Dict[str, Any]]] = {}
    older_versions: List[Dict[str, Any]] = []
    any_mermaid = False

    for vnum in all_v_nums:
        vkey = f"v{vnum}"
        vmeta = (meta.get("versions") or {}).get(vkey) or {}
        vdir = bundle_dir / vkey
        md_path = vdir / "report.md"
        if vnum not in embed_v_nums:
            older_versions.append({
                "v": vnum,
                "created_at": vmeta.get("created_at") or "",
                "author": vmeta.get("author") or "",
                "session": vmeta.get("session") or meta.get("active_session"),
                "md_rel": f"./{vkey}/report.md",
            })
            continue

        raw_md = md_path.read_text(encoding="utf-8") if md_path.is_file() else ""
        if redact:
            raw_md = _redact_markdown_source(raw_md)

        cached_entry: Optional[Dict[str, Any]] = None
        ckey = ""
        if vcache_dir is not None and md_path.is_file():
            ckey = _version_cache_key(
                raw_md, vdir, vnum, qlmd_bin=qlmd_bin, redact=redact, blocked_segments=eff_blocked
            )
            cfile = vcache_dir / f"{ckey}.json"
            if cfile.is_file():
                try:
                    loaded = json.loads(cfile.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict) and loaded.get("schema") == _VCACHE_SCHEMA:
                        cached_entry = loaded
                except Exception:
                    cached_entry = None

        if cached_entry is not None:
            pre = {
                "frontmatter": cached_entry["frontmatter"],
                "cockpit_viz_html": cached_entry["cockpit_viz_html"],
                "decisions": cached_entry["decisions"],
                "prose_chars": cached_entry["prose_chars"],
                "abridgement_warning": cached_entry["abridgement_warning"],
                "strict_issues": cached_entry["strict_issues"],
                "clean_md": cached_entry.get("clean_md", ""),
            }
            body_html = cached_entry["body_html"]
            headings = cached_entry["headings"]
            has_mermaid = bool(cached_entry["has_mermaid"])
            blocks_ir = cached_entry["blocks_ir"]
            for ak, av in (cached_entry.get("asset_pool") or {}).items():
                asset_pool[ak] = av
        else:
            pre = preprocess_markdown(raw_md)
            v_assets: Dict[str, str] = {}
            body_html, headings, has_mermaid = compile_report_body(
                clean_md=pre["clean_md"],
                slots=pre["slots"],
                version_dir=vdir,
                version_num=vnum,
                asset_pool=v_assets,
                qlmd_bin=qlmd_bin,
                blocked_segments=eff_blocked,
            )
            asset_pool.update(v_assets)
            blocks_ir = extract_blocks_ir(
                raw_md,
                frontmatter=pre["frontmatter"],
                decisions=pre["decisions"],
                headings=headings,
            )
            if vcache_dir is not None and ckey:
                try:
                    vcache_dir.mkdir(parents=True, exist_ok=True)
                    atomic_write_json(
                        vcache_dir / f"{ckey}.json",
                        {
                            "schema": _VCACHE_SCHEMA,
                            "frontmatter": pre["frontmatter"],
                            "cockpit_viz_html": pre["cockpit_viz_html"],
                            "decisions": pre["decisions"],
                            "prose_chars": pre["prose_chars"],
                            "abridgement_warning": pre["abridgement_warning"],
                            "strict_issues": pre.get("strict_issues") or [],
                            "clean_md": pre["clean_md"],
                            "body_html": body_html,
                            "headings": headings,
                            "has_mermaid": has_mermaid,
                            "blocks_ir": blocks_ir,
                            "asset_pool": v_assets,
                        },
                    )
                except OSError:
                    pass

        if pre["abridgement_warning"] and vnum == latest_v:
            warnings.append(
                f"[WARN] {meta['bundle_id']} v{vnum}: contains decisions but prose has only {pre['prose_chars']} chars (< 500)."
            )
        if vnum == latest_v:
            for si in pre.get("strict_issues") or []:
                warnings.append(f"[WARN] {meta['bundle_id']} v{vnum}: {si}")
            warnings.extend(
                _audit_version_images(
                    pre["clean_md"],
                    vdir,
                    str(meta.get("bundle_id") or ""),
                    vnum,
                    blocked_segments=eff_blocked,
                )
            )
            if meta.get("status") == "sealed":
                recorded_decs = comments_obj.get("decisions") or {}
                unresolved_decs = [d["id"] for d in (pre.get("decisions") or []) if d.get("id") and d["id"] not in recorded_decs]
                open_cnt = sum(
                    1
                    for c in (comments_obj.get("comments") or [])
                    if ((c.get("events") or [{}])[-1].get("state") != "resolved")
                )
                if unresolved_decs:
                    warnings.append(
                        f"[WARN] {meta['bundle_id']} v{vnum}: cannot publish sealed with unresolved decisions: {', '.join(unresolved_decs)}"
                    )
                if open_cnt > 0:
                    warnings.append(
                        f"[WARN] {meta['bundle_id']} v{vnum}: cannot publish sealed with {open_cnt} open comment(s)"
                    )
        if has_mermaid:
            any_mermaid = True
        blocks_ir_by_v[vnum] = blocks_ir
        compiled_versions[vkey] = {
            "v": vnum,
            "created_at": vmeta.get("created_at") or "",
            "author": vmeta.get("author") or "",
            "delta": vmeta.get("delta") or [],
            "session": vmeta.get("session") or meta.get("active_session"),
            "frontmatter": pre["frontmatter"],
            "cockpit_viz_html": pre["cockpit_viz_html"],
            "decisions": pre["decisions"],
            "headings": headings,
            "body_html": body_html,
            "has_mermaid": has_mermaid,
            "prose_chars": pre["prose_chars"],
            "abridgement_warning": pre["abridgement_warning"],
            "report_md": "" if redact else raw_md,
        }

    # Precompute all ordered version pairs among embed_v_nums (<= 3 pairs) in Python DP LCS
    diffs_map: Dict[str, Dict[str, Any]] = {}
    latest_diff: Optional[Dict[str, Any]] = None
    if len(embed_v_nums) >= 2:
        ann_ids: set[str] = set()
        ann_quotes: Dict[str, List[str]] = {}
        for c in comments_obj.get("comments") or []:
            evs = c.get("events") or []
            if (evs[-1].get("state") if evs else "") != "resolved":
                blk = str(c.get("block_id") or "")
                if blk:
                    ann_ids.add(blk)
                    if c.get("quote"):
                        ann_quotes.setdefault(blk, []).append(str(c["quote"]))
        for mk in comments_obj.get("marks") or []:
            blk = str(mk.get("block_id") or "")
            if blk:
                ann_ids.add(blk)
                qtxt = str(mk.get("exact") or mk.get("text") or "")
                if qtxt:
                    ann_quotes.setdefault(blk, []).append(qtxt)
        prev_vnum = embed_v_nums[-2]
        for idx_a, va in enumerate(embed_v_nums):
            for vb in embed_v_nums[idx_a + 1 :]:
                d_obj = diff_blocks_ir(
                    blocks_ir_by_v.get(va) or [],
                    blocks_ir_by_v.get(vb) or [],
                    annotated_block_ids=ann_ids,
                    annotated_quotes=ann_quotes,
                )
                d_obj["from_v"] = va
                d_obj["to_v"] = vb
                slim_d = _slim_diff_for_bake(d_obj)
                diffs_map[f"{va}->{vb}"] = slim_d
                if va == prev_vnum and vb == latest_v:
                    latest_diff = slim_d

    mermaid_script_tag = ""
    if any_mermaid:
        if paths is not None:
            ensure_vendor_mermaid(paths)
        mermaid_script_tag = '  <script defer src="../../_vendor/mermaid.min.js" data-mermaid-vendor="1"></script>\n'

    agents = ["agent"] if redact else get_agents()
    reviewer = "reviewer" if redact else get_reviewer()
    meta_for_bake = json.loads(json.dumps(meta))
    if demo_mode:
        meta_for_bake["workspace_path"] = f"~/projects/{meta_for_bake.get('project', 'demo')}"

    token_header = getattr(eff_hooks, "token_header", "X-AR-Token") or "X-AR-Token"
    meta_prefix = getattr(eff_hooks, "meta_prefix", "ar") or "ar"
    accepted_schemas = tuple(getattr(eff_hooks, "accepted_patch_schemas", ()) or ())
    patch_schema = accepted_schemas[0] if accepted_schemas else SCHEMA_PATCH
    inspect_base = "" if redact else eff_hooks.inspect_cmd(str(meta.get("bundle_id") or ""))

    baked_state = {
        "schema": SCHEMA_COMMENTS,
        "patch_schema": patch_schema,
        "demo_mode": bool(demo_mode),
        "locale": eff_locale,
        "i18n_bundles": get_all_bundles(),
        "bridge_token_header": token_header,
        "bridge_meta_prefix": meta_prefix,
        "inspect_cmd_base": inspect_base,
        "reviewer": reviewer,
        "agents": agents,
        "meta": meta_for_bake,
        "rev": int(comments_obj.get("rev") or 0),
        "comments": [_sanitize_comment_record(c) for c in (comments_obj.get("comments") or []) if isinstance(c, dict)],
        "deleted_comment_uids": comments_obj.get("deleted_comment_uids") or [],
        "deleted_mark_uids": comments_obj.get("deleted_mark_uids") or [],
        "marks": comments_obj.get("marks") or [],
        "decisions": comments_obj.get("decisions") or {},
        "owner_seq": int(comments_obj.get("owner_seq") or 1),
        "applied_event_uids": _collect_event_uids(comments_obj),
        "versions": compiled_versions,
        "older_versions": older_versions,
        "diffs": diffs_map,
        "latest_diff": latest_diff,
    }

    latest_v_obj = compiled_versions.get(f"v{latest_v}") or {}
    latest_title = (
        latest_v_obj.get("frontmatter", {}).get("title")
        or meta.get("slug")
        or "Agents Reports"
    )
    tldr_noscript = "".join(
        f"<li>{html_lib.escape(str(item))}</li>"
        for item in (latest_v_obj.get("frontmatter", {}).get("tldr") or [])[:5]
    )
    headings_noscript = "".join(
        f'<li id="{html_lib.escape(str(h.get("id") or ""))}">{html_lib.escape(str(h.get("text") or ""))}</li>'
        for h in (latest_v_obj.get("headings") or [])
        if h.get("id")
    )
    noscript_fallback = (
        f'<noscript><article class="a2ui-block spec-body">'
        f"<h1>{html_lib.escape(latest_title)}</h1>"
        f"{f'<ul>{tldr_noscript}</ul>' if tldr_noscript else ''}"
        f"{f'<nav><ul>{headings_noscript}</ul></nav>' if headings_noscript else ''}"
        f'<p>Enable JavaScript to inspect the full interactive workbench, or open <a href="./v{latest_v}/report.md">v{latest_v}/report.md</a>.</p>'
        f"</article></noscript>"
    )
    agent_options_html = "".join(
        f'<option value="{html_lib.escape(a)}">@{html_lib.escape(a)}</option>'
        for a in agents
    )

    shared_css = _read_asset("shared.css")
    view_js = _read_asset("ar_shell.js") + "\n" + _read_asset("view.js")
    tpl_nonce = secrets.token_hex(12)
    asset_marker = f"__AR_ASSET_POOL_{tpl_nonce}__"
    baked_marker = f"__AR_BAKED_STATE_{tpl_nonce}__"

    html_doc = f"""<!DOCTYPE html>
<html lang="{html_lib.escape(tr["lang"])}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  {BRAND_FAVICON_LINK_HTML}
  <script>
    try {{
      document.querySelector('meta[name="color-scheme"]').content =
        localStorage.getItem("ar-color-scheme") ?? "light dark";
      const fs = parseFloat(localStorage.getItem("ar-font-scale") || "1");
      if ([0.92, 1, 1.08, 1.16].includes(fs)) document.documentElement.style.setProperty("--font-scale", String(fs));
    }} catch (_) {{}}
  </script>
  <title>{html_lib.escape(latest_title)} · Agents Reports</title>
  <style>{shared_css}</style>
{mermaid_script_tag}</head>
<body>
  <div class="workbench-3" id="workbench-root">
    <aside class="pane-tree" id="pane-tree" aria-label="Outline and sessions">
      <div class="l-head">
        <a class="l-back-link" href="../../index.html" data-i18n-title="back_to_shelf" title="{html_lib.escape(tr["back_to_shelf"])}">{BRAND_LOGO_SVG_SM_HTML}<span>Agents Reports</span></a>
        <button type="button" class="icon-btn" id="btn-toggle-tree-desktop" data-i18n-title="collapse_sidebar" title="{html_lib.escape(tr["collapse_sidebar"])}" aria-label="{html_lib.escape(tr["collapse_sidebar"])}" aria-expanded="true" aria-controls="pane-tree">{SIDEBAR_TOGGLE_SVG_HTML}</button>
      </div>
      <div class="l-tab-bar">
        <div class="segmented full-width" role="radiogroup" id="left-tab-control" aria-label="Sidebar view">
          <input type="radio" name="leftTab" id="lt-toc" value="toc" checked><label for="lt-toc" data-i18n="outline">{html_lib.escape(tr["outline"])}</label>
          <input type="radio" name="leftTab" id="lt-sessions" value="sessions"><label for="lt-sessions" id="lbl-sessions-tab">{html_lib.escape(tr["sessions"])}</label>
        </div>
      </div>
      <div class="toc-scroll" id="left-toc-panel" role="navigation" aria-label="Report outline"></div>
      <div class="toc-scroll" id="left-sessions-panel" style="display:none;gap:8px;">
        <input type="search" class="search-input" id="shelf-search" data-i18n-placeholder="filter_sessions_ph" placeholder="{html_lib.escape(tr["filter_sessions_ph"])}">
        <div id="project-tree"></div>
      </div>
      <div class="l-foot" aria-label="Reading preferences">
        <button type="button" class="l-tool-btn" id="btn-font-dec" data-i18n-title="font_dec_title" title="{html_lib.escape(tr["font_dec_title"])}">A-</button>
        <button type="button" class="l-tool-btn" id="btn-font-inc" data-i18n-title="font_inc_title" title="{html_lib.escape(tr["font_inc_title"])}">A+</button>
        <button type="button" class="l-tool-btn" id="btn-toggle-width" data-i18n="wide" data-i18n-title="wide_title" title="{html_lib.escape(tr["wide_title"])}" aria-pressed="false">{html_lib.escape(tr["wide"])}</button>
        <button type="button" class="l-tool-btn" id="btn-toggle-mark-mode" data-i18n="mark" data-i18n-title="mark_title" title="{html_lib.escape(tr["mark_title"])}" aria-pressed="false">{html_lib.escape(tr["mark"])}</button>
        <button type="button" class="l-tool-btn" id="btn-open-inspector" data-i18n-title="md_btn_title" title="{html_lib.escape(tr["md_btn_title"])}">MD</button>
      </div>
    </aside>

    <div class="pane-center">
      <header class="topbar">
        <div class="topbar-left">
          <button type="button" class="btn-quiet mobile-nav-btn" id="btn-toggle-tree" data-i18n="outline">{html_lib.escape(tr["outline"])}</button>
          <button type="button" class="icon-btn expand-tree-btn" id="btn-expand-tree" data-i18n-title="expand_sidebar" title="{html_lib.escape(tr["expand_sidebar"])}" aria-label="{html_lib.escape(tr["expand_sidebar"])}">{SIDEBAR_TOGGLE_SVG_HTML}</button>
          <nav class="breadcrumb" aria-label="Current report" id="topbar-breadcrumb"></nav>
        </div>
        <div class="topbar-right">
          <div class="segmented" role="radiogroup" aria-label="Version view mode" id="view-mode-control">
            <input type="radio" name="viewMode" id="vm-latest" value="latest" checked><label for="vm-latest" data-i18n="latest">{html_lib.escape(tr["latest"])}</label>
            <input type="radio" name="viewMode" id="vm-prev" value="prev"><label for="vm-prev" data-i18n="prev">{html_lib.escape(tr["prev"])}</label>
            <input type="radio" name="viewMode" id="vm-diff" value="diff"><label for="vm-diff" data-i18n="diff" data-i18n-title="diff_title" title="{html_lib.escape(tr["diff_title"])}">{html_lib.escape(tr["diff"])}</label>
          </div>
          <button type="button" class="l-tool-btn topbar-tool-btn" id="btn-lang-toggle" data-i18n="lang_short" data-i18n-title="lang_toggle_title" title="{html_lib.escape(tr["lang_toggle_title"])}">{html_lib.escape(tr["lang_short"])}</button>
          <button type="button" class="l-tool-btn topbar-tool-btn" id="btn-theme-toggle" data-i18n-title="theme_title" title="{html_lib.escape(tr["theme_title"])}">{THEME_SVG_HTML}</button>
          <button type="button" class="btn-quiet" id="btn-toggle-rail" data-i18n-title="toggle_rail_title" title="{html_lib.escape(tr["toggle_rail_title"])}" aria-expanded="false" aria-controls="pane-rail">{html_lib.escape(tr["review"])}</button>
        </div>
      </header>

      <main class="pane-main" id="pane-main">
        <div class="surface-column" id="a2ui-surface-root">{noscript_fallback}</div>
      </main>
    </div>

    <div class="rail-backdrop" id="rail-backdrop" aria-hidden="true"></div>
    <aside class="pane-rail" id="pane-rail" aria-label="Review and decisions" aria-hidden="true">
      <div class="rail-header">
        <h2 id="rail-heading"><span data-i18n="review_heading">{html_lib.escape(tr["review_heading"])}</span><span class="rail-count-pill" id="rail-count-pill"></span></h2>
        <div class="rail-head-actions">
          <div class="segmented" role="radiogroup" aria-label="Comment filter">
            <input type="radio" name="commentFilter" id="cf-open" value="open" checked><label for="cf-open" data-i18n="open">{html_lib.escape(tr["open"])}</label>
            <input type="radio" name="commentFilter" id="cf-all" value="all"><label for="cf-all" data-i18n="all">{html_lib.escape(tr["all"])}</label>
          </div>
          <button type="button" class="icon-btn" id="btn-pin-rail" data-i18n-title="pin_rail_title" title="{html_lib.escape(tr["pin_rail_title"])}" aria-label="{html_lib.escape(tr["pin_rail_title"])}" aria-pressed="false">{PIN_SVG_HTML}</button>
          <button type="button" class="icon-btn" id="btn-close-rail" data-i18n-title="close_rail_title" title="{html_lib.escape(tr["close_rail_title"])}" aria-label="{html_lib.escape(tr["close_rail_title"])}">{CLOSE_SVG_HTML}</button>
        </div>
      </div>

      <div class="rail-tabs-bar" id="rail-tabs-bar" style="display:none;">
        <div class="segmented full-width" role="tablist" id="rail-tab-control" aria-label="Review panel tabs">
          <input type="radio" name="railTab" id="rt-comments" value="comments" checked><label for="rt-comments" id="lbl-rt-comments" data-i18n="rail_tab_comments">{html_lib.escape(tr["rail_tab_comments"])}</label>
          <input type="radio" name="railTab" id="rt-decisions" value="decisions"><label for="rt-decisions" id="lbl-rt-decisions" data-i18n="rail_tab_decisions">{html_lib.escape(tr["rail_tab_decisions"])}</label>
        </div>
      </div>

      <div class="rail-body">
        <div id="rail-decisions-wrap" style="display:flex;flex-direction:column;gap:10px;"></div>
        <div id="comment-list" style="display:flex;flex-direction:column;gap:8px;"></div>
      </div>

      <form class="composer" id="comment-form">
        <div class="composer-row">
          <div class="ui-select-wrap">
            <select class="ui-select" id="composer-block" name="composer-block" aria-label="Target section"></select>
            {CHEVRON_SVG_HTML}
          </div>
          <div class="ui-select-wrap">
            <select class="ui-select" id="composer-assignee" name="composer-assignee" aria-label="Assignee">
              {agent_options_html}
            </select>
            {CHEVRON_SVG_HTML}
          </div>
        </div>
        <div class="composer-quote-box" id="composer-quote-box">
          <span class="composer-quote-txt" id="composer-quote-txt"></span>
          <button type="button" class="btn-link" id="btn-clear-quote" data-i18n="clear">{html_lib.escape(tr["clear"])}</button>
        </div>
        <div class="composer-att-strip" id="composer-att-strip" aria-label="Pending screenshot attachments"></div>
        <input type="file" id="composer-att-input" accept="image/png,image/jpeg,image/webp" multiple hidden>
        <textarea id="composer-text" data-i18n-placeholder="composer_ph" placeholder="{html_lib.escape(tr["composer_ph"])}" aria-label="Comment text"></textarea>
        <div class="composer-submit-row">
          <div class="composer-tools">
            <button type="button" class="composer-tool-btn" id="btn-att-capture" style="display:none;" data-i18n-title="capture_title" title="{html_lib.escape(tr["capture_title"])}">{CAMERA_SVG_HTML}<span data-i18n="capture">{html_lib.escape(tr["capture"])}</span></button>
            <button type="button" class="composer-tool-btn" id="btn-att-pick" style="display:none;" data-i18n-title="image_title" title="{html_lib.escape(tr["image_title"])}">{IMAGE_SVG_HTML}<span data-i18n="image">{html_lib.escape(tr["image"])}</span></button>
            <span id="draft-status-label" class="comment-meta" data-i18n="auto_saved_local">{html_lib.escape(tr["auto_saved_local"])}</span>
          </div>
          <button type="submit" class="btn-quiet" data-i18n="add_note">{html_lib.escape(tr["add_note"])}</button>
        </div>
        <div class="rail-status-row">
          <span class="rail-status-lbl" data-i18n="report_status">{html_lib.escape(tr["report_status"])}</span>
          <div class="segmented" role="radiogroup" id="report-status-control" aria-label="Report status">
            <input type="radio" name="reportStatus" id="rs-reviewing" value="reviewing"><label for="rs-reviewing" data-i18n="status_reviewing">{html_lib.escape(tr["status_reviewing"])}</label>
            <input type="radio" name="reportStatus" id="rs-sealed" value="sealed"><label for="rs-sealed" data-i18n="status_sealed">{html_lib.escape(tr["status_sealed"])}</label>
            <input type="radio" name="reportStatus" id="rs-voided" value="voided"><label for="rs-voided" data-i18n="status_voided">{html_lib.escape(tr["status_voided"])}</label>
          </div>
        </div>
        <div class="rail-actions-bar">
          <button type="button" class="btn-quiet" id="btn-capsule-reload" style="display:none;" data-i18n="load_new">{html_lib.escape(tr["load_new"])}</button>
          <button type="button" class="btn-quiet" id="btn-capsule-save-only" style="display:none;" data-i18n="save_only">{html_lib.escape(tr["save_only"])}</button>
          <button type="button" class="btn-primary" id="btn-capsule-save-copy" data-i18n="export_patch_copy">{html_lib.escape(tr["export_patch_copy"])}</button>
        </div>
      </form>
      <div class="kbd-hint-bar">
        <span><kbd>J</kbd>/<kbd>K</kbd> · <kbd>N</kbd>/<kbd>P</kbd> · <kbd>R</kbd> · <kbd>?</kbd></span>
        <span id="kbd-submit-hint"><kbd>Cmd+Enter</kbd> submit</span>
      </div>
    </aside>
  </div>

  <dialog id="inspector-dialog" closedby="any" aria-labelledby="inspector-title">
    <div class="dialog-inner">
      <div class="dialog-head">
        <h2 id="inspector-title" data-i18n="inspector_title">{html_lib.escape(tr["inspector_title"])}</h2>
        <button type="button" class="btn-quiet" id="btn-close-inspector" data-i18n="close">{html_lib.escape(tr["close"])}</button>
      </div>
      <div class="dialog-body">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
          <div class="segmented" role="radiogroup" id="payload-tab-control">
            <input type="radio" name="payloadTab" id="pt-short" value="short" checked><label for="pt-short" data-i18n="inspect_cli">{html_lib.escape(tr["inspect_cli"])}</label>
            <input type="radio" name="payloadTab" id="pt-patch" value="patch"><label for="pt-patch" data-i18n="patch_json">{html_lib.escape(tr["patch_json"])}</label>
            <input type="radio" name="payloadTab" id="pt-md" value="md"><label for="pt-md">report.md</label>
          </div>
          <span class="comment-meta" id="dialog-byte-stat">0 B</span>
        </div>
        <pre class="code-pre" id="dialog-payload-code"></pre>
        <p class="decision-note" id="dialog-transport-note"></p>
      </div>
      <div class="dialog-foot">
        <span class="comment-meta" id="guard-status-line"></span>
        <div style="display:flex;gap:8px;flex-wrap:wrap;">
          <button type="button" class="btn-quiet" id="btn-reset-draft" data-i18n="reset_draft">{html_lib.escape(tr["reset_draft"])}</button>
          <button type="button" class="btn-primary" id="btn-copy-dialog" data-i18n="copy">{html_lib.escape(tr["copy"])}</button>
        </div>
      </div>
    </div>
  </dialog>

  <dialog id="lightbox-dialog" closedby="any" aria-labelledby="lightbox-title">
    <div class="dialog-inner">
      <div class="dialog-head">
        <h2 id="lightbox-title" data-i18n="lightbox_title">{html_lib.escape(tr["lightbox_title"])}</h2>
        <div style="display:flex;align-items:center;gap:8px;">
          <button type="button" class="btn-quiet" id="btn-lightbox-zoom" data-i18n="zoom_fit" title="Cycle fit, 100%, and 150% zoom">{html_lib.escape(tr["zoom_fit"])}</button>
          <button type="button" class="btn-quiet" id="btn-close-lightbox" data-i18n="close_esc">{html_lib.escape(tr["close_esc"])}</button>
        </div>
      </div>
      <div class="dialog-body">
        <div class="lb-tools-bar">
          <div class="lb-tool-group">
            <div class="segmented" role="radiogroup" id="lb-tool-control" aria-label="Image annotation tool">
              <input type="radio" name="lbTool" id="lbt-pin" value="pin" checked><label for="lbt-pin" data-i18n="pin_tool">{html_lib.escape(tr["pin_tool"])}</label>
              <input type="radio" name="lbTool" id="lbt-box" value="box"><label for="lbt-box" data-i18n="box_tool">{html_lib.escape(tr["box_tool"])}</label>
              <input type="radio" name="lbTool" id="lbt-pen" value="pen"><label for="lbt-pen" data-i18n="pen_tool">{html_lib.escape(tr["pen_tool"])}</label>
            </div>
            <button type="button" class="btn-quiet" id="btn-lb-undo" data-i18n="undo" title="Undo last markup">{html_lib.escape(tr["undo"])}</button>
            <button type="button" class="btn-quiet" id="btn-lb-clear" data-i18n="clear" title="Clear draft markup">{html_lib.escape(tr["clear"])}</button>
          </div>
          <span class="comment-meta" id="lightbox-pin-coord" data-i18n="lightbox_hint">{html_lib.escape(tr["lightbox_hint"])}</span>
        </div>
        <div class="lightbox-stage" id="lightbox-stage"></div>
        <form class="lightbox-inline-form" id="lightbox-pin-form">
          <input type="text" class="search-input" id="lightbox-pin-note" data-i18n-placeholder="lightbox_note_ph" placeholder="{html_lib.escape(tr["lightbox_note_ph"])}">
          <div class="ui-select-wrap">
            <select class="ui-select" id="lightbox-pin-assignee" name="lightbox-pin-assignee">
              {agent_options_html}
            </select>
            {CHEVRON_SVG_HTML}
          </div>
          <button type="submit" class="btn-primary" data-i18n="add_pin_note">{html_lib.escape(tr["add_pin_note"])}</button>
        </form>
      </div>
    </div>
  </dialog>

  <dialog id="shortcuts-dialog" closedby="any" aria-labelledby="shortcuts-title">
    <div class="dialog-inner">
      <div class="dialog-head">
        <h2 id="shortcuts-title" data-i18n="shortcuts_title">{html_lib.escape(tr["shortcuts_title"])}</h2>
        <button type="button" class="btn-quiet" id="btn-close-shortcuts" data-i18n="close_esc">{html_lib.escape(tr["close_esc"])}</button>
      </div>
      <div class="dialog-body">
        <div class="shortcuts-grid">
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>J</kbd> / <kbd>K</kbd></span><span data-i18n="kbd_nav_blocks">{html_lib.escape(tr["kbd_nav_blocks"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>N</kbd> / <kbd>P</kbd></span><span data-i18n="kbd_nav_open">{html_lib.escape(tr["kbd_nav_open"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>R</kbd></span><span data-i18n="kbd_resolve_cur">{html_lib.escape(tr["kbd_resolve_cur"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>F</kbd></span><span data-i18n="kbd_followup_cur">{html_lib.escape(tr["kbd_followup_cur"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>1</kbd>..<kbd>9</kbd></span><span data-i18n="kbd_pick_dec">{html_lib.escape(tr["kbd_pick_dec"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>C</kbd></span><span data-i18n="kbd_toggle_rail">{html_lib.escape(tr["kbd_toggle_rail"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>D</kbd></span><span data-i18n="kbd_toggle_diff">{html_lib.escape(tr["kbd_toggle_diff"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>M</kbd></span><span data-i18n="kbd_toggle_mark">{html_lib.escape(tr["kbd_toggle_mark"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>W</kbd> / <kbd>T</kbd></span><span data-i18n="kbd_toggle_wide">{html_lib.escape(tr["kbd_toggle_wide"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>Cmd+Enter</kbd></span><span data-i18n="kbd_submit_cmd">{html_lib.escape(tr["kbd_submit_cmd"])}</span></div>
          <div class="shortcut-row"><span class="shortcut-keys"><kbd>?</kbd></span><span data-i18n="kbd_help">{html_lib.escape(tr["kbd_help"])}</span></div>
        </div>
      </div>
    </div>
  </dialog>

  <div class="sel-popover" id="sel-popover" role="toolbar" aria-label="Text selection actions">
    <button type="button" class="btn-quiet" id="btn-sel-mark" style="padding:4px 10px;">{html_lib.escape(tr["highlight"])}</button>
    <button type="button" class="btn-primary" id="btn-sel-comment" style="padding:4px 12px;font-size:var(--text-xs);">{html_lib.escape(tr["comment_selection"])}</button>
  </div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>

  <script src="../../catalog.js"></script>
  <script type="application/json" id="ar-asset-pool">{asset_marker}</script>
  <script type="application/json" id="ar-baked-state">{baked_marker}</script>
  <script>{view_js}</script>
</body>
</html>
"""
    html_doc = _inject_exactly_once(html_doc, asset_marker, safe_json_for_script(asset_pool))
    html_doc = _inject_exactly_once(html_doc, baked_marker, safe_json_for_script(baked_state))
    return html_doc, warnings


def _resolve_standalone_img_src(raw_src: str, source_md: Path, http_mode: bool) -> str:
    s = raw_src.strip()
    low = s.lower()
    if low.startswith(("http://", "https://", "data:", "blob:")):
        return s
    if http_mode:
        return (
            "/api/md/asset?doc="
            + urllib.parse.quote(str(source_md), safe="")
            + "&src="
            + urllib.parse.quote(html_lib.unescape(s), safe="")
        )
    clean = html_lib.unescape(s).split("#", 1)[0].split("?", 1)[0]
    local_path = (source_md.parent / urllib.parse.unquote(clean)).resolve()
    try:
        local_path.relative_to(source_md.parent.resolve())
        return local_path.as_uri()
    except Exception:
        return s


def compile_standalone_md_body(
    source_md: Path,
    *,
    qlmd_bin: Optional[Path] = None,
    http_mode: bool = True,
) -> Dict[str, Any]:
    """Compile any allowlisted standalone .md file into sanitized HTML + AST outline."""
    src = source_md.expanduser().resolve()
    raw_md = src.read_text(encoding="utf-8", errors="replace")
    st = src.stat()
    mtime_ns = str(st.st_mtime_ns)
    mtime_str = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime))

    fm, body_md = parse_frontmatter(raw_md)
    mermaid_slots: Dict[str, str] = {}
    mermaid_idx = 0
    mermaid_nonce = secrets.token_hex(12)

    def _stash_mermaid(m: re.Match) -> str:
        nonlocal mermaid_idx
        mermaid_idx += 1
        tok = f"ARMRM_{mermaid_nonce}_{mermaid_idx:04d}_X"
        mermaid_slots[tok] = f'<div class="mermaid">\n{html_lib.escape(m.group(4), quote=True)}\n</div>'
        return f"{m.group(1)}\n\n{tok}\n\n"

    stashed_md = MERMAID_FENCE_RE.sub(_stash_mermaid, body_md)
    has_mermaid = bool(mermaid_slots)
    has_math = bool(MATH_RE.search(stashed_md))

    body_html, headings = compile_markdown(
        stashed_md,
        report_mode=False,
        slots=mermaid_slots,
        qlmd_bin=qlmd_bin,
    )

    def _rewrite_md_img(m: re.Match) -> str:
        pre, _q, img_src, post = m.group(1), m.group(2), m.group(3), m.group(4)
        resolved = _resolve_standalone_img_src(img_src, src, http_mode)
        attrs = f"{pre} {post}"
        if "class=" in attrs.lower():
            return f'<img{pre}src="{html_lib.escape(resolved, quote=True)}"{post}>'
        return f'<img class="md-zoom-img"{pre}src="{html_lib.escape(resolved, quote=True)}"{post}>'

    body_html = IMG_TAG_RE.sub(_rewrite_md_img, body_html)
    first_h1 = next((h["text"] for h in headings if int(h.get("level") or 0) == 1), "")
    doc_title = str(fm.get("title") or first_h1 or src.name).strip()

    return {
        "title": doc_title,
        "path": str(src),
        "filename": src.name,
        "parent_name": src.parent.name or "/",
        "compact_path": _compact_home(str(src)),
        "body_html": body_html,
        "headings": headings,
        "has_mermaid": has_mermaid,
        "has_math": has_math,
        "mtime_ns": mtime_ns,
        "mtime_str": mtime_str,
        "line_count": len(raw_md.splitlines()),
        "char_count": len(raw_md),
    }


def render_standalone_md_html(
    source_md: Path,
    *,
    qlmd_bin: Optional[Path] = None,
    mermaid_js_path: Optional[Path] = None,
    http_mode: bool = True,
    is_pinned: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> str:
    """Render a standalone local Markdown file inside the unified Agents Reports workbench."""
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    tr = get_strings(eff_locale)
    compiled = compile_standalone_md_body(source_md, qlmd_bin=qlmd_bin, http_mode=http_mode)

    mermaid_script_tag = ""
    if compiled["has_mermaid"] and mermaid_js_path is not None and mermaid_js_path.is_file():
        mrm_src = "/assets/mermaid.min.js" if http_mode else mermaid_js_path.resolve().as_uri()
        mermaid_script_tag = f'  <script defer src="{html_lib.escape(mrm_src, quote=True)}"></script>\n'

    back_href = "/reports/" if http_mode else "./index.html"
    pin_btn_html = (
        f'<button type="button" class="btn-quiet" id="btn-toggle-pin" data-i18n-title="pin_file" title="{html_lib.escape(tr["pin_file"])}" aria-pressed="false">{html_lib.escape(tr["pin_file"])}</button>'
        if http_mode
        else ""
    )
    promote_btn_html = (
        f'<button type="button" class="btn-quiet" id="btn-promote-report" data-i18n="promote_report" data-i18n-title="promote_report" title="{html_lib.escape(tr["promote_report"])}">{html_lib.escape(tr["promote_report"])}</button>'
        if http_mode
        else ""
    )
    recent_tab_html = (
        f'<input type="radio" name="leftTab" id="lt-recent" value="recent"><label for="lt-recent" id="lbl-recent-tab">{html_lib.escape(tr["recent"])}</label>'
        if http_mode
        else ""
    )

    client_cfg = {
        "path": compiled["path"],
        "compactPath": compiled["compact_path"],
        "title": compiled["title"],
        "mtimeNs": compiled["mtime_ns"],
        "mtimeStr": compiled["mtime_str"],
        "headings": compiled["headings"],
        "isPinned": bool(is_pinned),
        "locale": eff_locale,
        "i18n_bundles": get_all_bundles(),
        "bridgeTokenHeader": getattr(eff_hooks, "token_header", "X-AR-Token") or "X-AR-Token",
        "bridgeMetaPrefix": getattr(eff_hooks, "meta_prefix", "ar") or "ar",
    }

    shared_css = _read_asset("shared.css")
    md_editor_js = _read_asset("ar_shell.js") + "\n" + _read_asset("md_editor.js")
    md_cfg_marker = f"__AR_MD_CONFIG_{secrets.token_hex(12)}__"

    md_html = f"""<!DOCTYPE html>
<html lang="{html_lib.escape(tr["lang"])}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  {BRAND_FAVICON_LINK_HTML}
  <script>
    try {{
      document.querySelector('meta[name="color-scheme"]').content =
        localStorage.getItem("ar-color-scheme") ?? "light dark";
      const fs = parseFloat(localStorage.getItem("ar-font-scale") || "1");
      if ([0.92, 1, 1.08, 1.16].includes(fs)) document.documentElement.style.setProperty("--font-scale", String(fs));
    }} catch (_) {{}}
  </script>
  <title>{html_lib.escape(compiled["title"])} · Agents Reports</title>
  <style>{shared_css}</style>
{mermaid_script_tag}</head>
<body>
  <div class="workbench-3" id="workbench-root">
    <aside class="pane-tree" id="pane-tree" aria-label="Outline and recent files">
      <div class="l-head">
        <a class="l-back-link" href="{html_lib.escape(back_href, quote=True)}" title="{html_lib.escape(tr["back_to_shelf"])}">{BRAND_LOGO_SVG_SM_HTML}<span>Agents Reports</span></a>
        <button type="button" class="icon-btn" id="btn-toggle-tree-desktop" title="{html_lib.escape(tr["collapse_sidebar"])}" aria-label="{html_lib.escape(tr["collapse_sidebar"])}" aria-expanded="true" aria-controls="pane-tree">{SIDEBAR_TOGGLE_SVG_HTML}</button>
      </div>
      <div class="l-tab-bar">
        <div class="segmented full-width" role="radiogroup" id="left-tab-control" aria-label="Sidebar view">
          <input type="radio" name="leftTab" id="lt-toc" value="toc" checked><label for="lt-toc" data-i18n="outline">{html_lib.escape(tr["outline"])}</label>
          {recent_tab_html}
        </div>
      </div>
      <div class="toc-scroll" id="left-toc-panel" role="navigation" aria-label="Document outline"></div>
      <div class="toc-scroll" id="left-recent-panel" style="display:none;gap:8px;">
        <input type="search" class="search-input" id="md-recent-search" data-i18n-placeholder="filter_recent_ph" placeholder="{html_lib.escape(tr["filter_recent_ph"])}" aria-label="Filter recent files">
        <div id="md-recent-list" style="display:flex;flex-direction:column;gap:2px;"></div>
      </div>
      <div class="l-foot" aria-label="Reading preferences">
        <button type="button" class="l-tool-btn" id="btn-font-dec" data-i18n-title="font_dec_title" title="{html_lib.escape(tr["font_dec_title"])}">A-</button>
        <button type="button" class="l-tool-btn" id="btn-font-inc" data-i18n-title="font_inc_title" title="{html_lib.escape(tr["font_inc_title"])}">A+</button>
        <button type="button" class="l-tool-btn" id="btn-toggle-width" data-i18n="wide" data-i18n-title="wide_title" title="{html_lib.escape(tr["wide_title"])}" aria-pressed="false">{html_lib.escape(tr["wide"])}</button>
        <button type="button" class="l-tool-btn" id="btn-lang-toggle" data-i18n="lang_short" data-i18n-title="lang_toggle_title" title="{html_lib.escape(tr["lang_toggle_title"])}">{html_lib.escape(tr["lang_short"])}</button>
        <button type="button" class="l-tool-btn" id="btn-theme-toggle" data-i18n-title="theme_title" title="{html_lib.escape(tr["theme_title"])}">{THEME_SVG_HTML}</button>
        <button type="button" class="l-tool-btn" id="btn-copy-path" data-i18n="path_btn" data-i18n-title="path_btn_title" title="{html_lib.escape(tr["path_btn_title"])}">{html_lib.escape(tr["path_btn"])}</button>
      </div>
    </aside>

    <div class="pane-center">
      <header class="topbar">
        <div class="topbar-left">
          <button type="button" class="btn-quiet mobile-nav-btn" id="btn-toggle-tree" data-i18n="outline">{html_lib.escape(tr["outline"])}</button>
          <button type="button" class="icon-btn expand-tree-btn" id="btn-expand-tree" data-i18n-title="expand_sidebar" title="{html_lib.escape(tr["expand_sidebar"])}" aria-label="{html_lib.escape(tr["expand_sidebar"])}">{SIDEBAR_TOGGLE_SVG_HTML}</button>
          <nav class="breadcrumb" aria-label="Current file">
            <span>{html_lib.escape(compiled["parent_name"])}</span>
            <span aria-hidden="true">›</span>
            <strong>{html_lib.escape(compiled["filename"])}</strong>
          </nav>
        </div>
        <div class="topbar-right">
          <div class="segmented" role="radiogroup" aria-label="Preview or edit mode" id="md-mode-control">
            <input type="radio" name="mdMode" id="mm-preview" value="preview" checked><label for="mm-preview" data-i18n="preview">{html_lib.escape(tr["preview"])}</label>
            <input type="radio" name="mdMode" id="mm-edit" value="edit"><label for="mm-edit" data-i18n="edit_e">{html_lib.escape(tr["edit_e"])}</label>
          </div>
          {pin_btn_html}
          {promote_btn_html}
        </div>
      </header>

      <main class="pane-main" id="pane-main">
        <div class="surface-column" id="md-preview-shell">
          <div class="md-doc-meta-strip">
            <span class="md-doc-meta-path">{html_lib.escape(compiled["compact_path"])}</span>
            <span id="md-mtime-label">{html_lib.escape(compiled["mtime_str"])}</span>
          </div>
          <article class="a2ui-block spec-body" id="md-spec-body">{compiled["body_html"]}</article>
        </div>

        <section class="md-editor-shell" id="md-editor-shell" aria-label="In-place Markdown editor">
          <div class="md-editor-header">
            <div class="md-editor-header-left">
              <span class="md-editor-metrics" id="md-editor-metrics">{compiled["line_count"]} lines · {compiled["char_count"]} chars</span>
              <span class="md-dirty-badge" id="md-dirty-badge" data-i18n="unsaved_changes">{html_lib.escape(tr["unsaved_changes"])}</span>
            </div>
            <div class="md-editor-header-right">
              <button type="button" class="btn-quiet" id="md-editor-cancel" data-i18n="preview_esc">{html_lib.escape(tr["preview_esc"])}</button>
              <button type="button" class="btn-primary" id="md-editor-save" data-i18n="save_preview">{html_lib.escape(tr["save_preview"])}</button>
            </div>
          </div>
          <div class="md-conflict-banner" id="md-conflict-banner" role="alert">
            <span id="md-conflict-msg" data-i18n="conflict_msg">{html_lib.escape(tr["conflict_msg"])}</span>
            <div class="md-conflict-btns">
              <button type="button" class="btn-quiet" id="md-conflict-reload" data-i18n="reload_disk">{html_lib.escape(tr["reload_disk"])}</button>
              <button type="button" class="btn-quiet" id="md-conflict-force" data-i18n="force_overwrite">{html_lib.escape(tr["force_overwrite"])}</button>
            </div>
          </div>
          <textarea class="md-editor-textarea" id="md-editor-textarea" spellcheck="false" aria-label="Markdown source editor" placeholder="Loading Markdown source..."></textarea>
        </section>
      </main>
    </div>
  </div>

  <dialog id="md-lightbox" closedby="any" aria-labelledby="md-lightbox-title">
    <div class="dialog-inner">
      <div class="dialog-head">
        <h2 id="md-lightbox-title">{html_lib.escape(tr["preview"])}</h2>
        <button type="button" class="btn-quiet" id="btn-close-md-lightbox">{html_lib.escape(tr["close_esc"])}</button>
      </div>
      <div class="md-lightbox-body" id="md-lightbox-body"></div>
    </div>
  </dialog>

  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script type="application/json" id="ar-md-config">{md_cfg_marker}</script>
  <script>{md_editor_js}</script>
</body>
</html>
"""
    return _inject_exactly_once(md_html, md_cfg_marker, safe_json_for_script(client_cfg))


def _build_bundle_catalog_entry(
    bdir: Path,
    meta: Dict[str, Any],
    *,
    demo_mode: bool = False,
    hooks: Optional[BridgeHooks] = None,
) -> Dict[str, Any]:
    bid = str(meta.get("bundle_id") or f"{bdir.parent.name}/{bdir.name}")
    latest = int(meta.get("latest") or 1)
    v_md = bdir / f"v{latest}" / "report.md"
    fm, _ = (
        parse_frontmatter(_read_frontmatter_header(v_md))
        if v_md.is_file()
        else ({"title": meta.get("slug", bid), "tldr": []}, "")
    )
    c_obj = load_comments(bdir, bid)
    open_n = sum(
        1
        for c in (c_obj.get("comments") or [])
        if ((c.get("events") or [{}])[-1].get("state") != "resolved")
    )
    active_sess = dict(meta.get("active_session") or {})
    if "harness" in active_sess and "agent" not in active_sess:
        active_sess["agent"] = active_sess["harness"]
    if hooks is not None and not demo_mode:
        sid = str(active_sess.get("session_id") or "").strip()
        ag = str(active_sess.get("agent") or active_sess.get("harness") or "agent").strip()
        if sid and sid != "unbound":
            resolver = getattr(hooks, "resolve_live_session_title", None)
            if callable(resolver):
                try:
                    live_title = resolver(agent=ag, session_id=sid)
                    if isinstance(live_title, str) and live_title.strip():
                        active_sess["session_title"] = live_title.strip()
                except Exception:
                    pass
    latest_vmeta = (meta.get("versions") or {}).get(f"v{latest}") or {}
    project = str(meta.get("project") or bdir.parent.name)
    ws_path = f"~/projects/{project}" if demo_mode else str(meta.get("workspace_path") or f"~/projects/{project}")
    if demo_mode and active_sess.get("resume_cmd"):
        active_sess["resume_cmd"] = f"agents-reports inspect {bid}"

    return {
        "bundle_id": bid,
        "project": project,
        "workspace_path": ws_path,
        "date": meta.get("date") or bdir.name[:10],
        "updated_at": latest_vmeta.get("created_at") or meta.get("date") or "",
        "latest_version_published_at": latest_vmeta.get("created_at") or meta.get("date") or "",
        "slug": meta.get("slug") or bdir.name[11:],
        "title": fm.get("title") or meta.get("slug") or bid,
        "tldr": (fm.get("tldr") or [])[:2],
        "status": meta.get("status") or "reviewing",
        "latest": latest,
        "open_comments": open_n,
        "total_comments": len(c_obj.get("comments") or []),
        "active_session": active_sess,
        "view_href": f"./{bid}/view.html",
    }


def _build_sessions_from_bundles(items: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    sessions_map: Dict[str, Dict[str, Any]] = {}
    for it in items:
        s = it["active_session"] or {
            "agent": "agent",
            "session_id": "unbound",
            "session_short": "main",
            "session_title": "Unbound session",
            "resume_cmd": "",
        }
        agent_name = s.get("agent") or s.get("harness") or "agent"
        skey = f"{agent_name}:{s.get('session_id', 'unbound')}"
        if skey not in sessions_map:
            sessions_map[skey] = {
                "session_key": skey,
                "agent": agent_name,
                "harness": agent_name,
                "session_id": s.get("session_id", "unbound"),
                "session_short": s.get("session_short", "main"),
                "session_title": s.get("session_title", "Unbound session"),
                "workspace_path": it["workspace_path"],
                "resume_cmd": s.get("resume_cmd", ""),
                "latest_updated_at": it["updated_at"],
                "bundle_count": 0,
                "open_comments": 0,
                "bundle_ids": [],
            }
        entry = sessions_map[skey]
        entry["bundle_count"] += 1
        entry["open_comments"] += it["open_comments"]
        entry["bundle_ids"].append(it["bundle_id"])
        if it["updated_at"] > entry["latest_updated_at"]:
            entry["latest_updated_at"] = it["updated_at"]
    return sorted(sessions_map.values(), key=lambda x: x["latest_updated_at"], reverse=True)


def _shelf_rev_tag(locale: str, meta_prefix: str, window_prefix: str) -> str:
    h = hashlib.sha256()
    for part in (
        _read_asset("shared.css"),
        _read_asset("ar_shell.js"),
        _read_asset("shelf.js"),
        json.dumps(get_all_bundles(), sort_keys=True, ensure_ascii=False),
        locale,
        meta_prefix,
        window_prefix,
    ):
        h.update(part.encode("utf-8"))
        h.update(b"\x00")
    return f"<!-- ar-shelf-rev:{h.hexdigest()[:12]} -->"


def _render_shelf_index_html(
    *,
    locale: str = "en",
    meta_prefix: str = "ar",
    window_prefix: str = "AR",
) -> str:
    tr = get_strings(locale)
    shared_css = _read_asset("shared.css")
    shelf_js = _read_asset("ar_shell.js") + "\n" + _read_asset("shelf.js")
    rev_tag = _shelf_rev_tag(tr["lang"], meta_prefix, window_prefix)
    shelf_cfg = {
        "locale": tr["lang"],
        "i18n_bundles": get_all_bundles(),
        "bridgeMetaPrefix": meta_prefix,
        "bridgeWindowPrefix": window_prefix,
    }
    html_out = f"""<!DOCTYPE html>
{rev_tag}
<html lang="{html_lib.escape(tr["lang"])}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta name="color-scheme" content="light dark">
  {BRAND_FAVICON_LINK_HTML}
  <script>
    try {{
      document.querySelector('meta[name="color-scheme"]').content =
        localStorage.getItem("ar-color-scheme") ?? "light dark";
    }} catch (_) {{}}
  </script>
  <title>Agents Reports</title>
  <style>{shared_css}</style>
</head>
<body>
  <div class="shelf-shell" id="shelf-shell-root">
    <aside class="shelf-rail" id="pane-tree" aria-label="Navigation and workspaces">
      <div class="l-head">
        <a class="brand-lockup" href="./index.html">{BRAND_LOGO_SVG_HTML}<span>Agents Reports</span></a>
        <button type="button" class="icon-btn" id="btn-toggle-tree-desktop" title="{html_lib.escape(tr["collapse_sidebar"])}" aria-label="{html_lib.escape(tr["collapse_sidebar"])}" aria-expanded="true" aria-controls="pane-tree">{SIDEBAR_TOGGLE_SVG_HTML}</button>
      </div>
      <div class="shelf-rail-scroll">
        <div>
          <div class="rail-sec-lbl" data-i18n="views_sec">{html_lib.escape(tr["views_sec"])}</div>
          <div class="nav-list" id="nav-view-list"></div>
        </div>
        <div id="nav-docs-sec" style="display:none;">
          <div class="rail-sec-lbl" data-i18n="docs_sec">{html_lib.escape(tr["docs_sec"])}</div>
          <div class="nav-list" id="nav-docs-list"></div>
        </div>
        <div id="nav-agent-sec">
          <div class="rail-sec-lbl" data-i18n="agents_sec">{html_lib.escape(tr["agents_sec"])}</div>
          <div class="nav-list" id="nav-agent-list"></div>
        </div>
        <div>
          <div class="rail-sec-lbl" data-i18n="projects_sec">{html_lib.escape(tr["projects_sec"])}</div>
          <div class="nav-list" id="nav-project-list"></div>
        </div>
      </div>
    </aside>

    <div class="shelf-sheet">
      <header class="shelf-topbar">
        <div class="shelf-top-left">
          <button type="button" class="btn-quiet mobile-nav-btn" id="btn-toggle-tree" data-i18n="menu">{html_lib.escape(tr["menu"])}</button>
          <button type="button" class="icon-btn expand-tree-btn" id="btn-expand-tree" data-i18n-title="expand_sidebar" title="{html_lib.escape(tr["expand_sidebar"])}" aria-label="{html_lib.escape(tr["expand_sidebar"])}">{SIDEBAR_TOGGLE_SVG_HTML}</button>
          <div class="search-pill-wrap">
            <input type="search" class="search-pill-input" id="shelf-search" data-i18n-placeholder="search_reports_ph" placeholder="{html_lib.escape(tr["search_reports_ph"])}" aria-label="Search reports">
            <span class="search-pill-kbd" aria-hidden="true">Cmd+K</span>
          </div>
        </div>
        <div class="shelf-top-right">
          <span class="state-label reviewing" id="top-review-pill" style="display:none;"></span>
          <button type="button" class="lang-toggle" id="btn-lang-toggle" data-i18n="lang_short" data-i18n-title="lang_toggle_title" title="{html_lib.escape(tr["lang_toggle_title"])}">{html_lib.escape(tr["lang_short"])}</button>
          <button type="button" class="theme-toggle" id="btn-theme-toggle" data-i18n-title="theme_title" title="{html_lib.escape(tr["theme_title"])}">{THEME_SVG_HTML}</button>
        </div>
      </header>

      <main class="shelf-main">
        <div class="bento-grid">
          <div class="bento-left">
            <div id="shelf-hero-slot"></div>
            <div id="shelf-scope-slot"></div>
            <div class="shelf-tabs-bar">
              <div class="shelf-tabs" role="tablist" id="shelf-view-tabs">
                <button type="button" class="shelf-tab is-active" data-tab="latest" data-i18n="tab_latest" role="tab" aria-selected="true">{html_lib.escape(tr["tab_latest"])}</button>
                <button type="button" class="shelf-tab" data-tab="session" data-i18n="tab_session" role="tab" aria-selected="false">{html_lib.escape(tr["tab_session"])}</button>
                <button type="button" class="shelf-tab" data-tab="project" data-i18n="tab_project" role="tab" aria-selected="false">{html_lib.escape(tr["tab_project"])}</button>
              </div>
              <div class="layout-toggle" role="group" aria-label="Layout mode" id="shelf-layout-toggle">
                <button type="button" class="layout-btn is-active" data-layout="grid" title="Card grid view" aria-label="Card grid view" aria-pressed="true"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><rect x="2" y="2" width="4.8" height="4.8" rx="1"/><rect x="9.2" y="2" width="4.8" height="4.8" rx="1"/><rect x="2" y="9.2" width="4.8" height="4.8" rx="1"/><rect x="9.2" y="9.2" width="4.8" height="4.8" rx="1"/></svg></button>
                <button type="button" class="layout-btn" data-layout="list" title="Compact list view" aria-label="Compact list view" aria-pressed="false"><svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" aria-hidden="true"><path d="M2.5 4h11M2.5 8h11M2.5 12h11"/></svg></button>
              </div>
            </div>
            <div id="shelf-board-slot" style="display:flex;flex-direction:column;gap:18px;"></div>
          </div>
          <aside class="bento-right" id="shelf-bento-right"></aside>
        </div>
      </main>
    </div>
  </div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script type="application/json" id="ar-shelf-config">__AR_SHELF_CONFIG_DATA__</script>
  <script src="./catalog.js"></script>
  <script>{shelf_js}</script>
</body>
</html>
"""
    return _inject_exactly_once(html_out, "__AR_SHELF_CONFIG_DATA__", safe_json_for_script(shelf_cfg))


def _load_existing_catalog_unlocked(root: Path) -> Optional[Dict[str, Any]]:
    cat_p = root / "catalog.js"
    if not cat_p.is_file():
        return None
    try:
        raw = cat_p.read_text(encoding="utf-8")
        m = re.match(r"^\s*window\.__(?:AGENTS_REPORTS|OPEN_REPORT)_CATALOG__\s*=\s*(\{[\s\S]*\})\s*;?\s*$", raw)
        if not m:
            return None
        parsed = json.loads(m.group(1))
        if isinstance(parsed, dict) and isinstance(parsed.get("bundles"), list):
            return parsed
    except Exception:
        return None
    return None


def update_catalog_entry(
    paths: Dict[str, Any],
    bundle_id: str,
    *,
    demo_mode: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> Dict[str, Any]:
    """Incrementally update a single bundle entry in catalog.js under .catalog.lock (<5ms; never rewrites existing index.html)."""
    root: Path = paths["reports_root"]
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    bdir = validate_bundle_id(bundle_id, root)
    if bdir is None or not (bdir / "meta.json").is_file():
        return rebuild_global_shelf(paths, demo_mode=demo_mode, hooks=eff_hooks, locale=eff_locale)

    with catalog_lock(root):
        existing = _load_existing_catalog_unlocked(root)
        if existing is None:
            # Cold start or corrupted catalog.js: scan all bundles inside the same catalog_lock
            items: List[Dict[str, Any]] = []
            for meta_path in sorted(root.glob("*/*/meta.json")):
                try:
                    m_obj = json.loads(meta_path.read_text(encoding="utf-8"))
                    items.append(_build_bundle_catalog_entry(meta_path.parent, m_obj, demo_mode=demo_mode, hooks=eff_hooks))
                except Exception:
                    continue
        else:
            meta = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
            new_entry = _build_bundle_catalog_entry(bdir, meta, demo_mode=demo_mode, hooks=eff_hooks)
            items = [b for b in existing["bundles"] if isinstance(b, dict) and b.get("bundle_id") != bundle_id]
            items.append(new_entry)

        items.sort(key=lambda x: (x.get("updated_at") or "", x.get("bundle_id") or ""), reverse=True)
        catalog_obj = {
            "schema": SCHEMA_CATALOG,
            "demo_mode": bool(demo_mode),
            "generated_at": now_iso(),
            "root_local": "examples/" if demo_mode else _compact_home(str(root)),
            "sessions": _build_sessions_from_bundles(items),
            "bundles": items,
        }
        atomic_write_text(
            root / "catalog.js",
            f"window.__AGENTS_REPORTS_CATALOG__ = {safe_json_for_script(catalog_obj)};\n",
        )
        index_path = root / "index.html"
        meta_pfx = getattr(eff_hooks, "meta_prefix", "ar") or "ar"
        win_pfx = getattr(eff_hooks, "window_prefix", "AR") or "AR"
        expected_rev = _shelf_rev_tag(get_strings(eff_locale)["lang"], meta_pfx, win_pfx)
        need_index_write = not index_path.is_file()
        if not need_index_write:
            try:
                with index_path.open("r", encoding="utf-8", errors="ignore") as fh:
                    head_chunk = fh.read(256)
                if expected_rev not in head_chunk:
                    need_index_write = True
            except OSError:
                need_index_write = True
        if need_index_write:
            index_html = _render_shelf_index_html(
                locale=eff_locale,
                meta_prefix=meta_pfx,
                window_prefix=win_pfx,
            )
            atomic_write_text(index_path, index_html)
        return catalog_obj


def rebuild_global_shelf(
    paths: Dict[str, Any],
    *,
    demo_mode: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> Dict[str, Any]:
    """Scan all <reports_root>/*/*/meta.json under .catalog.lock -> atomically emit catalog.js & index.html (zero fetch)."""
    root: Path = paths["reports_root"]
    root.mkdir(parents=True, exist_ok=True)
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))

    with catalog_lock(root):
        items: List[Dict[str, Any]] = []
        for meta_path in sorted(root.glob("*/*/meta.json")):
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                continue
            items.append(_build_bundle_catalog_entry(meta_path.parent, meta, demo_mode=demo_mode, hooks=eff_hooks))

        items.sort(key=lambda x: (x["updated_at"], x["bundle_id"]), reverse=True)
        catalog_obj = {
            "schema": SCHEMA_CATALOG,
            "demo_mode": bool(demo_mode),
            "generated_at": now_iso(),
            "root_local": "examples/" if demo_mode else _compact_home(str(root)),
            "sessions": _build_sessions_from_bundles(items),
            "bundles": items,
        }
        atomic_write_text(
            root / "catalog.js",
            f"window.__AGENTS_REPORTS_CATALOG__ = {safe_json_for_script(catalog_obj)};\n",
        )
        index_html = _render_shelf_index_html(
            locale=eff_locale,
            meta_prefix=getattr(eff_hooks, "meta_prefix", "ar") or "ar",
            window_prefix=getattr(eff_hooks, "window_prefix", "AR") or "AR",
        )
        atomic_write_text(root / "index.html", index_html)
        return catalog_obj


# ==============================================================================
# 5. Subcommand Implementations (init / publish / inspect / seal / reopen / rebuild-index)
# ==============================================================================
INIT_TEMPLATE = """---
schema: agents-reports/v1
title: "{title}"
status: reviewing
base_v: null
tldr:
  - "Key conclusion 1: state the core decision and measurable impact."
  - "Key conclusion 2: summarize risk boundaries and rollback safeguards."
metrics:
  - {{ label: "Scope", value: "v1", sub: "Initial draft", tone: "ok" }}
  - {{ label: "Runtime", value: "Local", sub: "Zero cloud lock-in", tone: "ok" }}
---

```viz-flow title="Review Pipeline"
[report.md] Single SSOT -> [agents-reports] Compile -> [view.html] Annotate -> [inspect] Apply feedback
```

:::decision{{id="dec-primary" title="Primary Architecture Choice" options="Option_A:Option A (Recommended)|Option_B:Option B" default="Option_A" ref="blk-rationale"}}
Summarize the decision trade-off here while keeping full technical detail in the sections below.
:::

## 1. Context & Constraints {{#blk-context}}

Describe the current system state, verified measurements, constraints, and motivation for this proposal.

## 2. Architecture & Rationale {{#blk-rationale}}

Document the full design, failure handling, security boundaries, and trade-offs without abridging details.

## 3. Verification & Rollback {{#blk-risks}}

List exact verification commands, expected outputs, graceful degradation paths, and rollback steps.
"""


def cmd_init(
    *,
    project: str,
    slug: str,
    title: str = "",
    date_str: str = "",
    force: bool = False,
    paths: Dict[str, Any],
) -> Tuple[int, str]:
    d = date_str or now_date()
    proj = re.sub(r"[^A-Za-z0-9._-]+", "_", project.strip())
    sl = re.sub(r"[^A-Za-z0-9._-]+", "-", slug.strip().lower()).strip("-")
    bdir = paths["reports_root"] / proj / f"{d}_{sl}"
    v1_md = bdir / "v1" / "report.md"
    (bdir / "v1" / "assets").mkdir(parents=True, exist_ok=True)
    if v1_md.exists() and not force:
        return 1, f"Error: already exists -> {v1_md}"
    t = title or sl.replace("-", " ").title()
    atomic_write_text(v1_md, INIT_TEMPLATE.format(title=t.replace('"', "'")))
    return 0, str(v1_md)


def cmd_publish(
    *,
    md_file: str,
    paths: Dict[str, Any],
    project: str = "",
    slug: str = "",
    date_str: str = "",
    delta: Optional[List[str]] = None,
    agent: str = "agent",
    session_id: str = "",
    session_title: str = "",
    workspace: str = "",
    strict: bool = False,
    no_ingest: bool = False,
    demo_mode: bool = False,
    use_qlmd: bool = False,
    force_recompile_sealed: bool = False,
    open_browser: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    src = Path(md_file).expanduser().resolve()
    if not src.is_file():
        return 1, {"ok": False, "error": f"report.md not found: {src}"}

    raw_md = src.read_text(encoding="utf-8")
    fm, _ = parse_frontmatter(raw_md)
    root: Path = paths["reports_root"]

    bdir: Optional[Path] = None
    explicit_v: Optional[int] = None
    try:
        rel = src.relative_to(root)
        parts = rel.parts
        if len(parts) == 4 and re.match(r"^v\d+$", parts[2]) and parts[3] == "report.md":
            bdir = root / parts[0] / parts[1]
            explicit_v = int(parts[2][1:])
    except ValueError:
        pass

    if bdir is None:
        if not project or not slug:
            return 1, {"ok": False, "error": "Pass --project and --slug when publishing outside reports root"}
        d = date_str or now_date()
        proj = re.sub(r"[^A-Za-z0-9._-]+", "_", project.strip())
        sl = re.sub(r"[^A-Za-z0-9._-]+", "-", slug.strip().lower()).strip("-")
        bdir = root / proj / f"{d}_{sl}"

    bid = f"{bdir.parent.name}/{bdir.name}"
    meta_path = bdir / "meta.json"
    if meta_path.is_file() and (bdir / "view.html").is_file() and not force_recompile_sealed:
        with bundle_lock(bdir):
            try:
                pre_meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except Exception:
                pre_meta = {}
            if pre_meta.get("status") in ("sealed", "voided"):
                return 3, {
                    "ok": False,
                    "bundle_id": bid,
                    "error": (
                        f"Bundle {bid} is {pre_meta.get('status')} and frozen; "
                        "reopen first or pass --force-recompile-sealed."
                    ),
                }
    if meta_path.is_file() and not no_ingest:
        ingest_downloads_patches(paths, target_bundle_id=bid, hooks=eff_hooks)

    with bundle_lock(bdir):
        if meta_path.is_file():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if (
                meta.get("status") in ("sealed", "voided")
                and (bdir / "view.html").is_file()
                and not force_recompile_sealed
            ):
                return 3, {
                    "ok": False,
                    "bundle_id": bid,
                    "error": (
                        f"Bundle {bid} is {meta.get('status')} and frozen; "
                        "reopen first or pass --force-recompile-sealed."
                    ),
                }
        else:
            meta = {
                "schema": SCHEMA_META,
                "bundle_id": bid,
                "project": bdir.parent.name,
                "workspace_path": "",
                "date": bdir.name[:10],
                "slug": bdir.name[11:] if len(bdir.name) > 11 else bdir.name,
                "status": fm.get("status") or "reviewing",
                "latest": 0,
                "promoted_to": None,
                "active_session": {},
                "versions": {},
            }

        current_latest = int(meta.get("latest") or 0)
        if explicit_v is not None:
            vnum = explicit_v
        else:
            vnum = current_latest + 1 if current_latest > 0 else 1

        vkey = f"v{vnum}"
        vdir = bdir / vkey
        (vdir / "assets").mkdir(parents=True, exist_ok=True)
        target_md = vdir / "report.md"
        eff_blocked = set(getattr(eff_hooks, "extra_blocked_segments", ()) or ())
        if src != target_md:
            atomic_write_text(target_md, raw_md)
            for ref in _iter_markdown_image_refs(raw_md):
                if ref.startswith(("http://", "https://", "data:", "blob:")):
                    continue
                src_img = _resolve_confined_image(src.parent, ref, blocked_segments=eff_blocked)
                if src_img is not None:
                    dst_img = vdir / "assets" / src_img.name
                    if src_img != dst_img:
                        shutil.copy2(str(src_img), str(dst_img))

        ws_compact = (
            f"~/projects/{meta['project']}"
            if demo_mode
            else _compact_home(workspace or _git_root(Path.cwd()))
        )
        clean_agent = re.sub(r"[^A-Za-z0-9._-]+", "", (agent or "agent").strip().lower()) or "agent"
        default_title = (fm.get("title") or meta["slug"]).strip()
        resolved_sess = eff_hooks.resolve_session(
            agent=clean_agent,
            session_id=session_id,
            session_title=session_title,
            workspace=workspace or _git_root(Path.cwd()),
            bundle_id=bid,
            default_title=default_title,
        )
        if isinstance(resolved_sess, dict) and resolved_sess:
            sess_obj = dict(resolved_sess)
            sess_obj.setdefault("agent", sess_obj.get("harness") or clean_agent)
        else:
            sid = (session_id or "unbound").strip()
            sid_short = sid[:6] if sid != "unbound" else "main"
            stitle = (session_title or default_title).strip()
            sess_obj = {
                "agent": clean_agent,
                "session_id": sid,
                "session_short": sid_short,
                "session_title": stitle,
                "resume_cmd": eff_hooks.inspect_cmd(bid),
            }

        meta["workspace_path"] = ws_compact
        meta["active_session"] = sess_obj
        meta["latest"] = max(current_latest, vnum)
        meta.setdefault("versions", {})[vkey] = {
            "created_at": now_iso(),
            "sha256": sha256_bytes(target_md.read_bytes())[:16],
            "author": sess_obj.get("agent") or clean_agent,
            "delta": list(delta or []),
            "session": sess_obj,
        }
        atomic_write_json(meta_path, meta)

        comments_obj = load_comments(bdir, bid)
        if not (bdir / "comments.json").is_file():
            atomic_write_json(bdir / "comments.json", comments_obj)

        qlmd_path = paths.get("qlmd_bin") if use_qlmd or paths.get("qlmd_bin") else None
        view_html, warnings = render_bundle_view_html(
            bdir,
            meta,
            comments_obj,
            qlmd_bin=qlmd_path,
            demo_mode=demo_mode,
            paths=paths,
            hooks=eff_hooks,
            locale=eff_locale,
        )
        for w in warnings:
            sys.stderr.write(w + "\n")
        if strict and warnings:
            return 2, {"ok": False, "bundle_id": bid, "warnings": warnings}

        view_path = bdir / "view.html"
        atomic_write_text(view_path, view_html)

    # Strict non-nested lock hierarchy: release .bundle.lock BEFORE acquiring .catalog.lock
    update_catalog_entry(paths, bid, demo_mode=demo_mode, hooks=eff_hooks, locale=eff_locale)

    res_out = {
        "ok": True,
        "bundle_id": bid,
        "version": vkey,
        "view_html": str(view_path),
        "index_html": str(root / "index.html"),
        "warnings": warnings,
    }
    eff_hooks.on_after_publish(res_out, open_browser=open_browser)
    return 0, res_out


def cmd_inspect(
    *,
    bundle_id: str,
    paths: Dict[str, Any],
    ingest_downloads: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    bdir = validate_bundle_id(bundle_id, paths["reports_root"])
    if bdir is None or not (bdir / "meta.json").is_file():
        return 1, {"ok": False, "error": f"Invalid or missing bundle_id: {bundle_id}"}

    ingest_res: Dict[str, Any] = {"ingested_files": 0, "updated_bundles": [], "quarantined": [], "skipped": 0}
    if ingest_downloads:
        ingest_res = ingest_downloads_patches(paths, target_bundle_id=bundle_id, hooks=eff_hooks)

    needs_catalog_update = False
    with bundle_lock(bdir):
        meta = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
        comments_obj = load_comments(bdir, bundle_id)

        if ingest_res["ingested_files"] > 0:
            view_html, _ = render_bundle_view_html(
                bdir,
                meta,
                comments_obj,
                qlmd_bin=paths.get("qlmd_bin"),
                paths=paths,
                hooks=eff_hooks,
                locale=eff_locale,
            )
            atomic_write_text(bdir / "view.html", view_html)
            needs_catalog_update = True

    if needs_catalog_update:
        update_catalog_entry(paths, bundle_id, hooks=eff_hooks, locale=eff_locale)

    open_items: List[Dict[str, Any]] = []
    for c in comments_obj.get("comments") or []:
        evs = c.get("events") or []
        last = evs[-1] if evs else {}
        if last.get("state") != "resolved":
            item: Dict[str, Any] = {
                "short_id": c.get("short_id"),
                "uid": c.get("uid"),
                "block_id": c.get("block_id"),
                "assignee": c.get("assignee"),
                "note": (evs[0].get("note") if evs else ""),
                "pin": c.get("pin"),
            }
            raw_atts = c.get("attachments") or []
            if isinstance(raw_atts, list) and raw_atts:
                abs_atts: List[str] = []
                for a in raw_atts:
                    if isinstance(a, dict) and a.get("path"):
                        p = (bdir / str(a["path"])).resolve()
                        try:
                            p.relative_to(bdir.resolve())
                            abs_atts.append(str(p))
                        except ValueError:
                            pass
                if abs_atts:
                    item["attachments"] = abs_atts
            open_items.append(item)

    out: Dict[str, Any] = {
        "bundle_id": bundle_id,
        "status": meta.get("status"),
        "latest": meta.get("latest"),
        "active_session": meta.get("active_session"),
        "decisions": comments_obj.get("decisions") or {},
        "open_comments": open_items,
        "ingest": ingest_res,
    }
    if meta.get("void_reason"):
        out["void_reason"] = meta.get("void_reason")
    return 0, out


def cmd_seal_reopen(
    *,
    bundle_id: str,
    target_status: str,
    paths: Dict[str, Any],
    promoted_to: str = "",
    reason: str = "",
    force: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    bdir = validate_bundle_id(bundle_id, paths["reports_root"])
    if bdir is None or not (bdir / "meta.json").is_file():
        return 1, {"ok": False, "error": f"Invalid or missing bundle_id: {bundle_id}"}
    with bundle_lock(bdir):
        meta = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
        comments_obj = load_comments(bdir, bundle_id)
        if target_status == "sealed" and not force:
            open_cnt = sum(
                1
                for c in (comments_obj.get("comments") or [])
                if ((c.get("events") or [{}])[-1].get("state") != "resolved")
            )
            if open_cnt > 0:
                return 2, {"ok": False, "error": f"{open_cnt} open comments remain; resolve or pass --force"}
        meta["status"] = target_status
        if target_status == "sealed" and promoted_to:
            meta["promoted_to"] = promoted_to
        if target_status == "voided" and reason:
            meta["void_reason"] = reason.strip()
        atomic_write_json(bdir / "meta.json", meta)
        view_html, _ = render_bundle_view_html(
            bdir,
            meta,
            comments_obj,
            qlmd_bin=paths.get("qlmd_bin"),
            paths=paths,
            hooks=eff_hooks,
            locale=eff_locale,
        )
        atomic_write_text(bdir / "view.html", view_html)
    update_catalog_entry(paths, bundle_id, hooks=eff_hooks, locale=eff_locale)
    return 0, {"ok": True, "bundle_id": bundle_id, "status": target_status}


def cmd_doctor_anchors(paths: Dict[str, Any]) -> Tuple[int, Dict[str, Any]]:
    """Dry-run all active reviewing bundles to verify every comment block_id resolves against AST anchors."""
    root: Path = paths["reports_root"]
    checked = 0
    mismatches: List[Dict[str, Any]] = []
    builtin_blocks = {"blk-tldr", "blk-decisions", "blk-diff"}

    for meta_path in sorted(root.glob("*/*/meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        if meta.get("status") in ("sealed", "voided"):
            continue
        bdir = meta_path.parent
        bid = str(meta.get("bundle_id") or f"{bdir.parent.name}/{bdir.name}")
        latest = int(meta.get("latest") or 1)
        vdir = bdir / f"v{latest}"
        md_p = vdir / "report.md"
        if not md_p.is_file():
            continue
        checked += 1
        pre = preprocess_markdown(md_p.read_text(encoding="utf-8"))
        _, headings, _ = compile_report_body(
            clean_md=pre["clean_md"],
            slots=pre["slots"],
            version_dir=vdir,
            version_num=latest,
            asset_pool={},
            qlmd_bin=paths.get("qlmd_bin"),
        )
        valid_ids = set(builtin_blocks) | {str(h.get("id") or "") for h in headings}
        c_obj = load_comments(bdir, bid)
        for c in c_obj.get("comments") or []:
            blk = str(c.get("block_id") or "")
            if blk and blk not in valid_ids:
                mismatches.append({
                    "bundle_id": bid,
                    "short_id": c.get("short_id"),
                    "block_id": blk,
                    "available_headings": sorted(valid_ids - builtin_blocks),
                })

    return (0 if not mismatches else 1), {
        "ok": not mismatches,
        "checked_reviewing_bundles": checked,
        "mismatches": mismatches,
    }


def write_review_patch_md(
    bundle_dir: Path,
    meta: Dict[str, Any],
    comments_obj: Dict[str, Any],
    inspect_cmd: str,
) -> Path:
    """Write a concise, high-signal detached continuation prompt to v<latest>/review_patch.md."""
    latest = int(meta.get("latest") or 1)
    vdir = bundle_dir / f"v{latest}"
    vdir.mkdir(parents=True, exist_ok=True)
    out_path = vdir / "review_patch.md"

    open_comments: List[Dict[str, Any]] = []
    for c in comments_obj.get("comments") or []:
        evs = c.get("events") or []
        if (evs[-1].get("state") if evs else "") != "resolved":
            open_comments.append(c)

    lines = [
        f"# Detached Review Patch ({meta.get('bundle_id')} · v{latest})",
        "",
        f"- **Status**: `{meta.get('status') or 'reviewing'}`",
        f"- **Generated**: `{now_iso()}`",
        f"- **Inspect Command**: `{inspect_cmd}`",
        "",
    ]
    decs = comments_obj.get("decisions") or {}
    if decs:
        lines.append("## Decisions")
        for dk, dv in sorted(decs.items()):
            lines.append(f"- `{dk}`: **{dv}**")
        lines.append("")
    if open_comments:
        lines.append(f"## Open Comments ({len(open_comments)})")
        for c in open_comments:
            evs = c.get("events") or []
            note = str(evs[0].get("note") if evs else "").strip()
            lines.append(f"- **{c.get('short_id')}** (`{c.get('block_id')}`, @{c.get('assignee')}): {note}")
            if c.get("quote"):
                lines.append(f"  > {str(c['quote']).strip()}")
            for a in c.get("attachments") or []:
                if isinstance(a, dict) and a.get("path"):
                    lines.append(f"  - Attachment: `{a['path']}`")
        lines.append("")
    atomic_write_text(out_path, "\n".join(lines).rstrip() + "\n")
    return out_path


_REDACT_FILE_URI_RE = re.compile(r"file://[^\s\"'<>`)\]]+", re.IGNORECASE)
_REDACT_HOME_RE = re.compile(
    r"(?:/Users/|/home/)[A-Za-z0-9._-]+(?:/|(?=[\s\"'<>`)\],;:]|$))"
    r"|[A-Za-z]:(?:\\{1,2})Users(?:\\{1,2})[A-Za-z0-9._-]+(?:\\{1,2}|(?=[\s\"'<>`)\],;:]|$))"
)
_REDACT_PCT_HOME_RE = re.compile(
    r"(?:%2[fF](?:Users|home)%2[fF]|%5[cC]Users%5[cC])[A-Za-z0-9._%-]+(?:%2[fF]|%5[cC])?",
    re.IGNORECASE,
)
_REDACT_MAC_TMP_RE = re.compile(r"/private/var/folders/[A-Za-z0-9._/+%-]+")
_REDACT_VOLUMES_RE = re.compile(r"/Volumes/[A-Za-z0-9._%+ -]+(?:/[^\s\"'<>`)\],;:]*)?")
_REDACT_HTML_COMMENT_RE = re.compile(r"<!--[\s\S]*?-->")
_REDACT_SECRET_RE = re.compile(
    r"\b(?:sk-(?:proj-|live-|test-)?[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9_]{12,}|AIza[A-Za-z0-9_-]{20,}|AKIA[0-9A-Z]{16})\b"
)
_REDACT_PRIVATE_IP_RE = re.compile(
    r"\b(?:10\.(?:\d{1,3}\.){2}\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|172\.(?:1[6-9]|2\d|3[0-1])\.\d{1,3}\.\d{1,3})\b"
)
_EXPORT_SCRIPT_RE = re.compile(r"<script(\b[^>]*)>([\s\S]*?)</script>", re.IGNORECASE)


def _redact_string(raw: str) -> str:
    s = raw or ""
    s = _REDACT_FILE_URI_RE.sub("[REDACTED_URI]", s)
    s = _REDACT_PCT_HOME_RE.sub("~%2F", s)
    s = _REDACT_HOME_RE.sub(lambda m: "~/" if m.group(0).endswith(("/", "\\")) else "~", s)
    s = _REDACT_MAC_TMP_RE.sub("/tmp/[REDACTED]", s)
    s = _REDACT_VOLUMES_RE.sub("/Volumes/[REDACTED]", s)
    s = _REDACT_SECRET_RE.sub("[REDACTED_SECRET]", s)
    s = _REDACT_PRIVATE_IP_RE.sub("[REDACTED_IP]", s)
    return s


def _redact_markdown_source(raw_md: str) -> str:
    """Strip HTML comments and redact sensitive paths/secrets before Markdown compilation."""
    stripped = _REDACT_HTML_COMMENT_RE.sub("", raw_md or "")
    return _redact_string(stripped)


def _build_standalone_csp(html_doc: str) -> str:
    """Compute exact SHA-256 hashes for inline scripts so standalone exports need zero script unsafe-inline."""
    hashes: List[str] = []
    for m in _EXPORT_SCRIPT_RE.finditer(html_doc):
        attrs = m.group(1) or ""
        if re.search(r"\bsrc\s*=", attrs, re.IGNORECASE):
            continue
        if re.search(r"\btype\s*=\s*[\"']application/json[\"']", attrs, re.IGNORECASE):
            continue
        digest = base64.b64encode(hashlib.sha256(m.group(2).encode("utf-8")).digest()).decode("ascii")
        tok = f"'sha256-{digest}'"
        if tok not in hashes:
            hashes.append(tok)
    script_src = "script-src " + (" ".join(hashes) if hashes else "'none'")
    return (
        "default-src 'none'; "
        f"{script_src}; "
        "style-src 'unsafe-inline'; "
        "img-src data: blob:; "
        "connect-src 'none'; "
        "base-uri 'none'; "
        "form-action 'none'"
    )


def _shift_iso_to_pseudo_utc(ts_str: str) -> str:
    s = (ts_str or "").strip()
    if not s:
        return ""
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        return dt.strftime("%Y-%m-%dT%H:%M:%SZ")
    except Exception:
        return s[:10]


def cmd_export_standalone(
    *,
    bundle_id: str,
    paths: Dict[str, Any],
    out_path: Optional[str] = None,
    redact: bool = False,
    hooks: Optional[BridgeHooks] = None,
    locale: Optional[str] = None,
) -> Tuple[int, Dict[str, Any]]:
    """Export a zero-dependency single-file HTML report with strict CSP and optional allowlist redaction."""
    eff_hooks = hooks or DefaultBridgeHooks()
    eff_locale = normalize_locale(locale or getattr(eff_hooks, "locale", "en"))
    bdir = validate_bundle_id(bundle_id, paths["reports_root"])
    if bdir is None or not (bdir / "meta.json").is_file():
        return 1, {"ok": False, "error": f"Invalid or missing bundle_id: {bundle_id}"}

    meta_raw = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
    comments_raw = load_comments(bdir, bundle_id)

    orig_project = str(meta_raw.get("project") or bdir.parent.name)
    proj_date = str(meta_raw.get("date") or bdir.name[:10])
    proj_slug = str(meta_raw.get("slug") or bdir.name[11:])
    proj_bid = f"shared/{proj_date}_{proj_slug}" if redact else str(meta_raw.get("bundle_id") or bundle_id)

    # Allowlist projection of meta & comments
    meta_proj: Dict[str, Any] = {
        "schema": SCHEMA_META,
        "bundle_id": proj_bid,
        "project": "shared" if redact else orig_project,
        "workspace_path": "~/workspace" if redact else str(meta_raw.get("workspace_path") or ""),
        "date": proj_date,
        "slug": proj_slug,
        "status": str(meta_raw.get("status") or "reviewing"),
        "latest": int(meta_raw.get("latest") or 1),
        "active_session": (
            {"agent": "agent", "session_id": "redacted", "session_short": "pub", "session_title": "Standalone Export", "resume_cmd": ""}
            if redact
            else dict(meta_raw.get("active_session") or {})
        ),
        "versions": {},
    }
    for vk, vm in (meta_raw.get("versions") or {}).items():
        if not isinstance(vm, dict):
            continue
        ts_val = str(vm.get("created_at") or "")
        meta_proj["versions"][vk] = {
            "created_at": _shift_iso_to_pseudo_utc(ts_val) if redact else ts_val,
            "author": "agent" if redact else str(vm.get("author") or "agent"),
            "delta": [_redact_string(str(d)) for d in (vm.get("delta") or [])] if redact else list(vm.get("delta") or []),
            "session": meta_proj["active_session"],
        }

    raw_decs = comments_raw.get("decisions") or {}
    proj_decs = (
        {str(k): _redact_string(str(v)) for k, v in raw_decs.items()}
        if redact and isinstance(raw_decs, dict)
        else dict(raw_decs)
    )
    comments_proj: Dict[str, Any] = {
        "schema": SCHEMA_COMMENTS,
        "bundle_id": meta_proj["bundle_id"],
        "owner_seq": int(comments_raw.get("owner_seq") or 1),
        "decisions": proj_decs,
        "comments": [],
        "marks": [],
        "applied_event_uids": [],
    }
    if not redact:
        comments_proj["comments"] = list(comments_raw.get("comments") or [])
        comments_proj["marks"] = list(comments_raw.get("marks") or [])
    else:
        for c in comments_raw.get("comments") or []:
            evs = [
                {
                    "ts": _shift_iso_to_pseudo_utc(str(ev.get("ts") or "")),
                    "state": str(ev.get("state") or "open"),
                    "actor": "reviewer",
                    "note": _redact_string(str(ev.get("note") or "")),
                }
                for ev in (c.get("events") or [])
            ]
            comments_proj["comments"].append({
                "short_id": str(c.get("short_id") or ""),
                "uid": str(c.get("uid") or ""),
                "block_id": str(c.get("block_id") or "blk-tldr"),
                "version": int(c.get("version") or 1) if str(c.get("version") or "").isdigit() else 1,
                "assignee": "agent",
                "quote": _redact_string(str(c.get("quote") or "")),
                "events": evs,
            })

    html_doc, _warnings = render_bundle_view_html(
        bdir,
        meta_proj,
        comments_proj,
        qlmd_bin=paths.get("qlmd_bin"),
        demo_mode=True,
        paths=None,
        hooks=DefaultBridgeHooks(),
        locale=eff_locale,
        redact=bool(redact),
    )

    # Strip all external script tags (catalog.js & _vendor/mermaid.min.js) and local asset src refs
    html_doc = re.sub(r'\s*<script[^>]+src="\.\./\.\./catalog\.js"[^>]*></script>', "", html_doc)
    html_doc = re.sub(r'\s*<script[^>]+data-mermaid-vendor="1"[^>]*></script>', "", html_doc)
    html_doc = re.sub(r'\s+data-local-src="[^"]*"', "", html_doc)

    if redact:
        html_doc = _redact_string(html_doc)
        for label, rx in (
            ("local home path", _REDACT_HOME_RE),
            ("file URI", _REDACT_FILE_URI_RE),
            ("URL-encoded home path", _REDACT_PCT_HOME_RE),
            ("macOS private temp path", _REDACT_MAC_TMP_RE),
            ("macOS mounted volume path", _REDACT_VOLUMES_RE),
            ("secret token", _REDACT_SECRET_RE),
            ("private IP", _REDACT_PRIVATE_IP_RE),
        ):
            leaked = rx.search(html_doc)
            if leaked:
                return 2, {"ok": False, "error": f"Redaction check failed ({label}): residual '{leaked.group(0)}'"}

    # Inject strict single-file zero-exfiltration <meta> CSP (with exact SHA-256 script hashes) + referrer policy
    csp_val = _build_standalone_csp(html_doc)
    csp_meta = (
        f'  <meta http-equiv="Content-Security-Policy" content="{csp_val}">\n'
        '  <meta name="referrer" content="no-referrer">\n'
    )
    html_doc = html_doc.replace('<meta name="color-scheme" content="light dark">\n', '<meta name="color-scheme" content="light dark">\n' + csp_meta, 1)

    dest = Path(out_path).expanduser().resolve() if out_path else (bdir / f"{meta_proj['slug']}.standalone.html")
    atomic_write_text(dest, html_doc)
    return 0, {
        "ok": True,
        "bundle_id": bundle_id,
        "out": str(dest),
        "bytes": dest.stat().st_size,
        "redacted": bool(redact),
    }
