"""Core SSOT report compiler, patch ingestor, shelf builder, and standalone Markdown renderer."""
from __future__ import annotations

import base64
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
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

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
    return json.dumps(obj, ensure_ascii=False).replace("</", "<\\/")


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


def preprocess_markdown(raw_md: str) -> Dict[str, Any]:
    """Extract frontmatter, cockpit viz, decisions, and details into trusted slots."""
    fm, body = parse_frontmatter(raw_md)
    lines = body.split("\n")

    cockpit_viz_html: List[str] = []
    decisions: List[Dict[str, Any]] = []
    slots: Dict[str, str] = {}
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
        "clean_md": "\n".join(cleaned_lines).strip() + "\n",
        "prose_chars": prose_chars,
        "abridgement_warning": bool(decisions and prose_chars < 500),
    }


def compile_report_body(
    *,
    clean_md: str,
    slots: Dict[str, str],
    version_dir: Path,
    version_num: int,
    asset_pool: Dict[str, str],
    qlmd_bin: Optional[Path] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Compile clean Markdown -> sanitized HTML + AST headings + bound media figures."""
    body_html, headings = compile_markdown(
        clean_md,
        report_mode=True,
        slots=slots,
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
        rel_clean = urllib.parse.unquote(src)
        local_img = (version_dir / rel_clean).resolve()
        if not local_img.is_file():
            local_img = (version_dir / "assets" / Path(rel_clean).name).resolve()
        if local_img.is_file():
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
    return body_html, headings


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


def merge_comments_patch(base: Dict[str, Any], patch: Dict[str, Any]) -> Tuple[Dict[str, Any], int]:
    """Deterministically merge patch into base by immutable uid & event_uid (idempotent)."""
    merged = json.loads(json.dumps(base))
    added_events = 0

    merged["owner_seq"] = max(int(merged.get("owner_seq") or 1), int(patch.get("owner_seq") or 1))
    if isinstance(patch.get("decisions"), dict):
        merged.setdefault("decisions", {}).update(patch["decisions"])

    applied_set = set(_collect_event_uids(merged))
    for eu in patch.get("applied_event_uids") or []:
        if eu:
            applied_set.add(str(eu))

    by_uid: Dict[str, Dict[str, Any]] = {}
    for c in merged.get("comments") or []:
        if c.get("uid"):
            by_uid[str(c["uid"])] = c

    for pc in patch.get("comments") or []:
        uid = str(pc.get("uid") or "").strip()
        if not uid:
            continue
        if uid not in by_uid:
            new_c = json.loads(json.dumps(pc))
            for ev in new_c.get("events") or []:
                if ev.get("event_uid"):
                    applied_set.add(str(ev["event_uid"]))
            applied_set.add(uid)
            by_uid[uid] = new_c
            added_events += max(1, len(new_c.get("events") or []))
            continue

        target = by_uid[uid]
        seen_keys = {
            (ev.get("event_uid") or "", ev.get("ts") or "", ev.get("state") or "", ev.get("actor") or "", ev.get("note") or "")
            for ev in target.get("events") or []
        }
        seen_euids = {str(ev["event_uid"]) for ev in target.get("events") or [] if ev.get("event_uid")}
        for ev in pc.get("events") or []:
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
        if isinstance(pc.get("attachments"), list) and pc["attachments"]:
            cur_atts = list(target.get("attachments") or [])
            seen_att = {str(a.get("id") or a.get("path") or "") for a in cur_atts if isinstance(a, dict)}
            for a in pc["attachments"]:
                if not isinstance(a, dict):
                    continue
                ak = str(a.get("id") or a.get("path") or "")
                if ak and ak not in seen_att:
                    cur_atts.append(a)
                    seen_att.add(ak)
            target["attachments"] = cur_atts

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
    if isinstance(patch.get("marks"), list):
        merged["marks"] = patch["marks"]
    merged["applied_event_uids"] = sorted(applied_set)
    return merged, added_events


def ingest_downloads_patches(
    paths: Dict[str, Any], target_bundle_id: Optional[str] = None
) -> Dict[str, Any]:
    """Scan ~/Downloads/__ar_patch__*.json, validate, replay chronologically, unlink consumed."""
    dl_dir: Path = paths["downloads_dir"]
    reports_root: Path = paths["reports_root"]
    bad_dir: Path = paths["bad_patches_dir"]
    summary: Dict[str, Any] = {"ingested_files": 0, "updated_bundles": [], "quarantined": [], "skipped": 0}
    if not dl_dir.is_dir():
        return summary

    candidates: List[Tuple[int, float, Path, Dict[str, Any]]] = []
    now_ts = time.time()

    for p in sorted(dl_dir.glob("__ar_patch__*.json")):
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

        if not isinstance(payload, dict) or payload.get("schema") != SCHEMA_PATCH:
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


def render_bundle_view_html(
    bundle_dir: Path,
    meta: Dict[str, Any],
    comments_obj: Dict[str, Any],
    *,
    qlmd_bin: Optional[Path] = None,
    demo_mode: bool = False,
) -> Tuple[str, List[str]]:
    """Compile latest 3 versions into a self-contained Inset Rounded-Sheet view.html."""
    warnings: List[str] = []
    latest_v = int(meta.get("latest") or 1)
    all_v_nums = sorted(
        int(k[1:]) for k in (meta.get("versions") or {}).keys() if k.startswith("v") and k[1:].isdigit()
    )
    embed_v_nums = all_v_nums[-MAX_EMBED_VERSIONS:] if all_v_nums else [latest_v]

    asset_pool: Dict[str, str] = {}
    compiled_versions: Dict[str, Dict[str, Any]] = {}
    older_versions: List[Dict[str, Any]] = []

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
        pre = preprocess_markdown(raw_md)
        if pre["abridgement_warning"] and vnum == latest_v:
            warnings.append(
                f"[WARN] {meta['bundle_id']} v{vnum}: contains decisions but prose has only {pre['prose_chars']} chars (< 500)."
            )
        body_html, headings = compile_report_body(
            clean_md=pre["clean_md"],
            slots=pre["slots"],
            version_dir=vdir,
            version_num=vnum,
            asset_pool=asset_pool,
            qlmd_bin=qlmd_bin,
        )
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
            "prose_chars": pre["prose_chars"],
            "abridgement_warning": pre["abridgement_warning"],
            "report_md": raw_md,
        }

    agents = get_agents()
    reviewer = get_reviewer()
    meta_for_bake = json.loads(json.dumps(meta))
    if demo_mode:
        meta_for_bake["workspace_path"] = f"~/projects/{meta_for_bake.get('project', 'demo')}"

    baked_state = {
        "schema": SCHEMA_COMMENTS,
        "patch_schema": SCHEMA_PATCH,
        "demo_mode": bool(demo_mode),
        "reviewer": reviewer,
        "agents": agents,
        "meta": meta_for_bake,
        "comments": comments_obj.get("comments") or [],
        "deleted_comment_uids": comments_obj.get("deleted_comment_uids") or [],
        "marks": comments_obj.get("marks") or [],
        "decisions": comments_obj.get("decisions") or {},
        "owner_seq": int(comments_obj.get("owner_seq") or 1),
        "applied_event_uids": _collect_event_uids(comments_obj),
        "versions": compiled_versions,
        "older_versions": older_versions,
    }

    latest_v_obj = compiled_versions.get(f"v{latest_v}") or {}
    latest_title = (
        latest_v_obj.get("frontmatter", {}).get("title")
        or meta.get("slug")
        or "Agents Reports"
    )
    noscript_fallback = (
        f'<noscript><article class="a2ui-block spec-body">'
        f"<h1>{html_lib.escape(latest_title)}</h1>"
        f"{latest_v_obj.get('body_html', '')}"
        f"</article></noscript>"
    )
    agent_options_html = "".join(
        f'<option value="{html_lib.escape(a)}">@{html_lib.escape(a)}</option>'
        for a in agents
    )

    shared_css = _read_asset("shared.css")
    view_js = _read_asset("view.js")

    html_doc = f"""<!DOCTYPE html>
<html lang="en">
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
</head>
<body>
  <div class="workbench-3" id="workbench-root">
    <aside class="pane-tree" id="pane-tree" aria-label="Outline and sessions">
      <div class="l-head">
        <a class="l-back-link" href="../../index.html" title="Back to Agents Reports shelf">{BRAND_LOGO_SVG_SM_HTML}<span>Agents Reports</span></a>
        <button type="button" class="icon-btn" id="btn-toggle-tree-desktop" title="Collapse sidebar (T)" aria-label="Collapse sidebar" aria-expanded="true" aria-controls="pane-tree">{SIDEBAR_TOGGLE_SVG_HTML}</button>
      </div>
      <div class="l-tab-bar">
        <div class="segmented full-width" role="radiogroup" id="left-tab-control" aria-label="Sidebar view">
          <input type="radio" name="leftTab" id="lt-toc" value="toc" checked><label for="lt-toc">Outline</label>
          <input type="radio" name="leftTab" id="lt-sessions" value="sessions"><label for="lt-sessions" id="lbl-sessions-tab">Sessions</label>
        </div>
      </div>
      <div class="toc-scroll" id="left-toc-panel" role="navigation" aria-label="Report outline"></div>
      <div class="toc-scroll" id="left-sessions-panel" style="display:none;gap:8px;">
        <input type="search" class="search-input" id="shelf-search" placeholder="Filter sessions, #ID, or title...">
        <div id="project-tree"></div>
      </div>
      <div class="l-foot" aria-label="Reading preferences">
        <button type="button" class="l-tool-btn" id="btn-font-dec" title="Decrease font size (-)">A-</button>
        <button type="button" class="l-tool-btn" id="btn-font-inc" title="Increase font size (+)">A+</button>
        <button type="button" class="l-tool-btn" id="btn-toggle-width" title="Toggle wide reading mode (W)" aria-pressed="false">Wide</button>
        <button type="button" class="l-tool-btn" id="btn-toggle-mark-mode" title="Toggle highlighter mode (M)" aria-pressed="false">Mark</button>
        <button type="button" class="l-tool-btn" id="btn-theme-toggle" title="Toggle light or dark theme">{THEME_SVG_HTML}</button>
        <button type="button" class="l-tool-btn" id="btn-open-inspector" title="Inspect patch payload and raw Markdown">MD</button>
      </div>
    </aside>

    <div class="pane-center">
      <header class="topbar">
        <div class="topbar-left">
          <button type="button" class="btn-quiet mobile-nav-btn" id="btn-toggle-tree">Outline</button>
          <button type="button" class="icon-btn expand-tree-btn" id="btn-expand-tree" title="Expand sidebar (T)" aria-label="Expand sidebar">{SIDEBAR_TOGGLE_SVG_HTML}</button>
          <nav class="breadcrumb" aria-label="Current report" id="topbar-breadcrumb"></nav>
        </div>
        <div class="topbar-right">
          <div class="segmented" role="radiogroup" aria-label="Version view mode" id="view-mode-control">
            <input type="radio" name="viewMode" id="vm-latest" value="latest" checked><label for="vm-latest">Latest</label>
            <input type="radio" name="viewMode" id="vm-prev" value="prev"><label for="vm-prev">Prev</label>
            <input type="radio" name="viewMode" id="vm-diff" value="diff"><label for="vm-diff" title="Toggle version diff (D)">Diff</label>
          </div>
          <button type="button" class="btn-quiet" id="btn-toggle-rail" title="Toggle review and decisions rail (C)" aria-expanded="false" aria-controls="pane-rail">Review</button>
        </div>
      </header>

      <main class="pane-main" id="pane-main">
        <div class="surface-column" id="a2ui-surface-root">{noscript_fallback}</div>
      </main>
    </div>

    <div class="rail-backdrop" id="rail-backdrop" aria-hidden="true"></div>
    <aside class="pane-rail" id="pane-rail" aria-label="Review and decisions" aria-hidden="true">
      <div class="rail-header">
        <h2 id="rail-heading"><span>Review</span><span class="rail-count-pill" id="rail-count-pill"></span></h2>
        <div class="rail-head-actions">
          <div class="segmented" role="radiogroup" aria-label="Comment filter">
            <input type="radio" name="commentFilter" id="cf-open" value="open" checked><label for="cf-open">Open</label>
            <input type="radio" name="commentFilter" id="cf-all" value="all"><label for="cf-all">All</label>
          </div>
          <button type="button" class="icon-btn" id="btn-pin-rail" title="Pin review rail across reports" aria-label="Pin review rail" aria-pressed="false">{PIN_SVG_HTML}</button>
          <button type="button" class="icon-btn" id="btn-close-rail" title="Close review rail (Esc)" aria-label="Close review rail">{CLOSE_SVG_HTML}</button>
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
          <button type="button" class="btn-link" id="btn-clear-quote">Clear</button>
        </div>
        <div class="composer-att-strip" id="composer-att-strip" aria-label="Pending screenshot attachments"></div>
        <input type="file" id="composer-att-input" accept="image/png,image/jpeg,image/webp" multiple hidden>
        <textarea id="composer-text" placeholder="Add a comment (Enter to add, Cmd+V to paste screenshot)..." aria-label="Comment text"></textarea>
        <div class="composer-submit-row">
          <div class="composer-tools">
            <button type="button" class="composer-tool-btn" id="btn-att-capture" style="display:none;" title="Capture screen region (macOS screencapture)">{CAMERA_SVG_HTML}<span>Capture</span></button>
            <button type="button" class="composer-tool-btn" id="btn-att-pick" style="display:none;" title="Attach PNG, JPEG, or WebP screenshot">{IMAGE_SVG_HTML}<span>Image</span></button>
            <span id="draft-status-label" class="comment-meta">Auto-saved locally</span>
          </div>
          <button type="submit" class="btn-quiet">Add Note</button>
        </div>
        <div class="rail-status-row">
          <span class="rail-status-lbl">Report Status</span>
          <div class="segmented" role="radiogroup" id="report-status-control" aria-label="Report status">
            <input type="radio" name="reportStatus" id="rs-reviewing" value="reviewing"><label for="rs-reviewing">In Review</label>
            <input type="radio" name="reportStatus" id="rs-sealed" value="sealed"><label for="rs-sealed">Sealed</label>
            <input type="radio" name="reportStatus" id="rs-voided" value="voided"><label for="rs-voided">Voided</label>
          </div>
        </div>
        <div class="rail-actions-bar">
          <button type="button" class="btn-quiet" id="btn-capsule-reload" style="display:none;">Load New</button>
          <button type="button" class="btn-quiet" id="btn-lgtm" title="Seal and approve when zero open comments remain">LGTM Seal</button>
          <button type="button" class="btn-quiet is-danger" id="btn-void" title="Mark proposal voided (preserves disk files and open comments) and notify session">Void</button>
          <button type="button" class="btn-quiet" id="btn-capsule-save-only" style="display:none;">Save Only</button>
          <button type="button" class="btn-primary" id="btn-capsule-save-copy">Export Patch &amp; Copy</button>
        </div>
      </form>
      <div class="kbd-hint-bar">
        <span><kbd>J</kbd>/<kbd>K</kbd> sections · <kbd>C</kbd> rail · <kbd>M</kbd> mark</span>
        <span id="kbd-submit-hint"><kbd>Cmd+Shift+C</kbd> submit</span>
      </div>
    </aside>
  </div>

  <dialog id="inspector-dialog" closedby="any" aria-labelledby="inspector-title">
    <div class="dialog-inner">
      <div class="dialog-head">
        <h2 id="inspector-title">Review Payload &amp; Markdown Source</h2>
        <button type="button" class="btn-quiet" id="btn-close-inspector">Close</button>
      </div>
      <div class="dialog-body">
        <div style="display:flex;align-items:center;justify-content:space-between;gap:12px;flex-wrap:wrap;">
          <div class="segmented" role="radiogroup" id="payload-tab-control">
            <input type="radio" name="payloadTab" id="pt-short" value="short" checked><label for="pt-short">Inspect CLI</label>
            <input type="radio" name="payloadTab" id="pt-patch" value="patch"><label for="pt-patch">Patch JSON</label>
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
          <button type="button" class="btn-quiet" id="btn-reset-draft">Reset Local Draft</button>
          <button type="button" class="btn-primary" id="btn-copy-dialog">Copy</button>
        </div>
      </div>
    </div>
  </dialog>

  <dialog id="lightbox-dialog" closedby="any" aria-labelledby="lightbox-title">
    <div class="dialog-inner">
      <div class="dialog-head">
        <h2 id="lightbox-title">Image Inspection &amp; Markup</h2>
        <div style="display:flex;align-items:center;gap:8px;">
          <button type="button" class="btn-quiet" id="btn-lightbox-zoom" title="Cycle fit, 100%, and 150% zoom">Zoom: Fit</button>
          <button type="button" class="btn-quiet" id="btn-close-lightbox">Close (Esc)</button>
        </div>
      </div>
      <div class="dialog-body">
        <div class="lb-tools-bar">
          <div class="lb-tool-group">
            <div class="segmented" role="radiogroup" id="lb-tool-control" aria-label="Image annotation tool">
              <input type="radio" name="lbTool" id="lbt-pin" value="pin" checked><label for="lbt-pin">Pin</label>
              <input type="radio" name="lbTool" id="lbt-box" value="box"><label for="lbt-box">Box</label>
              <input type="radio" name="lbTool" id="lbt-pen" value="pen"><label for="lbt-pen">Pen</label>
            </div>
            <button type="button" class="btn-quiet" id="btn-lb-undo" title="Undo last markup">Undo</button>
            <button type="button" class="btn-quiet" id="btn-lb-clear" title="Clear draft markup">Clear</button>
          </div>
          <span class="comment-meta" id="lightbox-pin-coord">Click image to place a pin, drag a box, or sketch</span>
        </div>
        <div class="lightbox-stage" id="lightbox-stage"></div>
        <form class="lightbox-inline-form" id="lightbox-pin-form">
          <input type="text" class="search-input" id="lightbox-pin-note" placeholder="Add an image annotation note and press Enter...">
          <div class="ui-select-wrap">
            <select class="ui-select" id="lightbox-pin-assignee" name="lightbox-pin-assignee">
              {agent_options_html}
            </select>
            {CHEVRON_SVG_HTML}
          </div>
          <button type="submit" class="btn-primary">Add Pin Note</button>
        </form>
      </div>
    </div>
  </dialog>

  <div class="sel-popover" id="sel-popover" role="toolbar" aria-label="Text selection actions">
    <button type="button" class="btn-quiet" id="btn-sel-mark" style="padding:4px 10px;">Highlight</button>
    <button type="button" class="btn-primary" id="btn-sel-comment" style="padding:4px 12px;font-size:var(--text-xs);">Comment Selection</button>
  </div>
  <div class="toast" id="toast" role="status" aria-live="polite"></div>

  <script src="../../catalog.js"></script>
  <script>
    window.__ASSET_POOL__ = {safe_json_for_script(asset_pool)};
    window.__BAKED_STATE__ = {safe_json_for_script(baked_state)};
  </script>
  <script>{view_js}</script>
</body>
</html>
"""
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
) -> str:
    """Render a standalone local Markdown file inside the unified Agents Reports workbench."""
    compiled = compile_standalone_md_body(source_md, qlmd_bin=qlmd_bin, http_mode=http_mode)

    mermaid_script_tag = ""
    if compiled["has_mermaid"] and mermaid_js_path is not None and mermaid_js_path.is_file():
        mrm_src = "/assets/mermaid.min.js" if http_mode else mermaid_js_path.resolve().as_uri()
        mermaid_script_tag = f'  <script src="{html_lib.escape(mrm_src, quote=True)}"></script>\n'

    back_href = "/reports/" if http_mode else "./index.html"
    pin_btn_html = (
        '<button type="button" class="btn-quiet" id="btn-toggle-pin" title="Pin to Markdown list" aria-pressed="false">Pin</button>'
        if http_mode
        else ""
    )
    promote_btn_html = (
        '<button type="button" class="btn-quiet" id="btn-promote-report" title="Promote into a versioned report bundle">Promote to Report</button>'
        if http_mode
        else ""
    )
    recent_tab_html = (
        '<input type="radio" name="leftTab" id="lt-recent" value="recent"><label for="lt-recent" id="lbl-recent-tab">Recent</label>'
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
    }

    shared_css = _read_asset("shared.css")
    md_editor_js = _read_asset("md_editor.js")

    return f"""<!DOCTYPE html>
<html lang="en">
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
        <a class="l-back-link" href="{html_lib.escape(back_href, quote=True)}" title="Back to Agents Reports shelf">{BRAND_LOGO_SVG_SM_HTML}<span>Agents Reports</span></a>
        <button type="button" class="icon-btn" id="btn-toggle-tree-desktop" title="Collapse sidebar (T)" aria-label="Collapse sidebar" aria-expanded="true" aria-controls="pane-tree">{SIDEBAR_TOGGLE_SVG_HTML}</button>
      </div>
      <div class="l-tab-bar">
        <div class="segmented full-width" role="radiogroup" id="left-tab-control" aria-label="Sidebar view">
          <input type="radio" name="leftTab" id="lt-toc" value="toc" checked><label for="lt-toc">Outline</label>
          {recent_tab_html}
        </div>
      </div>
      <div class="toc-scroll" id="left-toc-panel" role="navigation" aria-label="Document outline"></div>
      <div class="toc-scroll" id="left-recent-panel" style="display:none;gap:8px;">
        <input type="search" class="search-input" id="md-recent-search" placeholder="Filter recent Markdown..." aria-label="Filter recent files">
        <div id="md-recent-list" style="display:flex;flex-direction:column;gap:2px;"></div>
      </div>
      <div class="l-foot" aria-label="Reading preferences">
        <button type="button" class="l-tool-btn" id="btn-font-dec" title="Decrease font size (-)">A-</button>
        <button type="button" class="l-tool-btn" id="btn-font-inc" title="Increase font size (+)">A+</button>
        <button type="button" class="l-tool-btn" id="btn-toggle-width" title="Toggle wide reading mode (W)" aria-pressed="false">Wide</button>
        <button type="button" class="l-tool-btn" id="btn-theme-toggle" title="Toggle light or dark theme">{THEME_SVG_HTML}</button>
        <button type="button" class="l-tool-btn" id="btn-copy-path" title="Copy absolute file path">Path</button>
      </div>
    </aside>

    <div class="pane-center">
      <header class="topbar">
        <div class="topbar-left">
          <button type="button" class="btn-quiet mobile-nav-btn" id="btn-toggle-tree">Outline</button>
          <button type="button" class="icon-btn expand-tree-btn" id="btn-expand-tree" title="Expand sidebar (T)" aria-label="Expand sidebar">{SIDEBAR_TOGGLE_SVG_HTML}</button>
          <nav class="breadcrumb" aria-label="Current file">
            <span>{html_lib.escape(compiled["parent_name"])}</span>
            <span aria-hidden="true">›</span>
            <strong>{html_lib.escape(compiled["filename"])}</strong>
          </nav>
        </div>
        <div class="topbar-right">
          <div class="segmented" role="radiogroup" aria-label="Preview or edit mode" id="md-mode-control">
            <input type="radio" name="mdMode" id="mm-preview" value="preview" checked><label for="mm-preview">Preview</label>
            <input type="radio" name="mdMode" id="mm-edit" value="edit"><label for="mm-edit">Edit (E)</label>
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
              <span class="md-dirty-badge" id="md-dirty-badge">Unsaved changes</span>
            </div>
            <div class="md-editor-header-right">
              <button type="button" class="btn-quiet" id="md-editor-cancel">Preview (Esc)</button>
              <button type="button" class="btn-primary" id="md-editor-save">Save &amp; Preview (Cmd+S)</button>
            </div>
          </div>
          <div class="md-conflict-banner" id="md-conflict-banner" role="alert">
            <span id="md-conflict-msg">File was modified externally.</span>
            <div class="md-conflict-btns">
              <button type="button" class="btn-quiet" id="md-conflict-reload">Reload from Disk</button>
              <button type="button" class="btn-quiet" id="md-conflict-force">Force Overwrite</button>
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
        <h2 id="md-lightbox-title">Preview</h2>
        <button type="button" class="btn-quiet" id="btn-close-md-lightbox">Close (Esc)</button>
      </div>
      <div class="md-lightbox-body" id="md-lightbox-body"></div>
    </div>
  </dialog>

  <div class="toast" id="toast" role="status" aria-live="polite"></div>
  <script>window.__AR_MD_CONFIG__ = {safe_json_for_script(client_cfg)};</script>
  <script>{md_editor_js}</script>
</body>
</html>
"""


def rebuild_global_shelf(paths: Dict[str, Any], *, demo_mode: bool = False) -> Dict[str, Any]:
    """Scan all <reports_root>/*/*/meta.json -> atomically emit catalog.js & index.html (zero fetch)."""
    root: Path = paths["reports_root"]
    root.mkdir(parents=True, exist_ok=True)
    items: List[Dict[str, Any]] = []

    for meta_path in sorted(root.glob("*/*/meta.json")):
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
        except Exception:
            continue
        bdir = meta_path.parent
        bid = str(meta.get("bundle_id") or f"{bdir.parent.name}/{bdir.name}")
        latest = int(meta.get("latest") or 1)
        v_md = bdir / f"v{latest}" / "report.md"
        fm, _ = (
            parse_frontmatter(v_md.read_text(encoding="utf-8"))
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
        latest_vmeta = (meta.get("versions") or {}).get(f"v{latest}") or {}
        project = str(meta.get("project") or bdir.parent.name)
        ws_path = f"~/projects/{project}" if demo_mode else str(meta.get("workspace_path") or f"~/projects/{project}")
        if demo_mode and active_sess.get("resume_cmd"):
            active_sess["resume_cmd"] = f"agents-reports inspect {bid}"

        items.append({
            "bundle_id": bid,
            "project": project,
            "workspace_path": ws_path,
            "date": meta.get("date") or bdir.name[:10],
            "updated_at": latest_vmeta.get("created_at") or meta.get("date") or "",
            "slug": meta.get("slug") or bdir.name[11:],
            "title": fm.get("title") or meta.get("slug") or bid,
            "tldr": (fm.get("tldr") or [])[:2],
            "status": meta.get("status") or "reviewing",
            "latest": latest,
            "open_comments": open_n,
            "total_comments": len(c_obj.get("comments") or []),
            "active_session": active_sess,
            "view_href": f"./{bid}/view.html",
        })

    items.sort(key=lambda x: (x["updated_at"], x["bundle_id"]), reverse=True)

    sessions_map: Dict[str, Dict[str, Any]] = {}
    for it in items:
        s = it["active_session"] or {
            "agent": "agent",
            "session_id": "unbound",
            "session_short": "main",
            "session_title": "Unbound session",
            "resume_cmd": "",
        }
        skey = f"{s.get('agent', 'agent')}:{s.get('session_id', 'unbound')}"
        if skey not in sessions_map:
            sessions_map[skey] = {
                "session_key": skey,
                "agent": s.get("agent", "agent"),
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

    sessions_list = sorted(sessions_map.values(), key=lambda x: x["latest_updated_at"], reverse=True)

    catalog_obj = {
        "schema": SCHEMA_CATALOG,
        "demo_mode": bool(demo_mode),
        "generated_at": now_iso(),
        "root_local": "examples/" if demo_mode else _compact_home(str(root)),
        "sessions": sessions_list,
        "bundles": items,
    }
    atomic_write_text(
        root / "catalog.js",
        f"window.__AGENTS_REPORTS_CATALOG__ = {safe_json_for_script(catalog_obj)};\n",
    )

    shared_css = _read_asset("shared.css")
    shelf_js = _read_asset("shelf.js")

    index_html = f"""<!DOCTYPE html>
<html lang="en">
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
        <button type="button" class="icon-btn" id="btn-toggle-tree-desktop" title="Collapse sidebar (T)" aria-label="Collapse sidebar" aria-expanded="true" aria-controls="pane-tree">{SIDEBAR_TOGGLE_SVG_HTML}</button>
      </div>
      <div class="shelf-rail-scroll">
        <div>
          <div class="rail-sec-lbl">Views</div>
          <div class="nav-list" id="nav-view-list"></div>
        </div>
        <div id="nav-docs-sec" style="display:none;">
          <div class="rail-sec-lbl">Documents</div>
          <div class="nav-list" id="nav-docs-list"></div>
        </div>
        <div id="nav-agent-sec">
          <div class="rail-sec-lbl">Agents</div>
          <div class="nav-list" id="nav-agent-list"></div>
        </div>
        <div>
          <div class="rail-sec-lbl">Projects</div>
          <div class="nav-list" id="nav-project-list"></div>
        </div>
      </div>
    </aside>

    <div class="shelf-sheet">
      <header class="shelf-topbar">
        <div class="shelf-top-left">
          <button type="button" class="btn-quiet mobile-nav-btn" id="btn-toggle-tree">Menu</button>
          <button type="button" class="icon-btn expand-tree-btn" id="btn-expand-tree" title="Expand sidebar (T)" aria-label="Expand sidebar">{SIDEBAR_TOGGLE_SVG_HTML}</button>
          <div class="search-pill-wrap">
            <input type="search" class="search-pill-input" id="shelf-search" placeholder="Search sessions, #ID, titles, or projects..." aria-label="Search reports">
            <span class="search-pill-kbd" aria-hidden="true">Cmd+K</span>
          </div>
        </div>
        <div class="shelf-top-right">
          <span class="state-label reviewing" id="top-review-pill" style="display:none;"></span>
          <button type="button" class="theme-toggle" id="btn-theme-toggle" title="Toggle light or dark theme">{THEME_SVG_HTML}</button>
        </div>
      </header>

      <main class="shelf-main">
        <div class="bento-grid">
          <div class="bento-left">
            <div id="shelf-hero-slot"></div>
            <div id="shelf-scope-slot"></div>
            <div class="shelf-tabs-bar">
              <div class="shelf-tabs" role="tablist" id="shelf-view-tabs">
                <button type="button" class="shelf-tab is-active" data-tab="latest" role="tab" aria-selected="true">Latest</button>
                <button type="button" class="shelf-tab" data-tab="session" role="tab" aria-selected="false">By Session</button>
                <button type="button" class="shelf-tab" data-tab="project" role="tab" aria-selected="false">By Project</button>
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
  <script src="./catalog.js"></script>
  <script>{shelf_js}</script>
</body>
</html>
"""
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
) -> Tuple[int, Dict[str, Any]]:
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
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        if not no_ingest:
            ingest_downloads_patches(paths, target_bundle_id=bid)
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
    if src != target_md:
        atomic_write_text(target_md, raw_md)
        for m in re.finditer(r"!\[[^\]]*\]\(([^)]+)\)", raw_md):
            ref = m.group(1).strip()
            if ref.startswith(("http://", "https://", "data:")):
                continue
            src_img = (src.parent / urllib.parse.unquote(ref)).resolve()
            if src_img.is_file():
                dst_img = vdir / "assets" / src_img.name
                if src_img != dst_img:
                    shutil.copy2(str(src_img), str(dst_img))

    ws_compact = (
        f"~/projects/{meta['project']}"
        if demo_mode
        else _compact_home(workspace or _git_root(Path.cwd()))
    )
    clean_agent = re.sub(r"[^A-Za-z0-9._-]+", "", (agent or "agent").strip().lower()) or "agent"
    sid = (session_id or "unbound").strip()
    sid_short = sid[:6] if sid != "unbound" else "main"
    stitle = (session_title or fm.get("title") or meta["slug"]).strip()
    sess_obj = {
        "agent": clean_agent,
        "session_id": sid,
        "session_short": sid_short,
        "session_title": stitle,
        "resume_cmd": f"agents-reports inspect {bid}",
    }

    meta["workspace_path"] = ws_compact
    meta["active_session"] = sess_obj
    meta["latest"] = max(current_latest, vnum)
    meta.setdefault("versions", {})[vkey] = {
        "created_at": now_iso(),
        "sha256": sha256_bytes(target_md.read_bytes())[:16],
        "author": clean_agent,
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
    )
    for w in warnings:
        sys.stderr.write(w + "\n")
    if strict and warnings:
        return 2, {"ok": False, "bundle_id": bid, "warnings": warnings}

    view_path = bdir / "view.html"
    atomic_write_text(view_path, view_html)
    rebuild_global_shelf(paths, demo_mode=demo_mode)

    return 0, {
        "ok": True,
        "bundle_id": bid,
        "version": vkey,
        "view_html": str(view_path),
        "index_html": str(root / "index.html"),
        "warnings": warnings,
    }


def cmd_inspect(
    *,
    bundle_id: str,
    paths: Dict[str, Any],
    ingest_downloads: bool = False,
) -> Tuple[int, Dict[str, Any]]:
    bdir = validate_bundle_id(bundle_id, paths["reports_root"])
    if bdir is None or not (bdir / "meta.json").is_file():
        return 1, {"ok": False, "error": f"Invalid or missing bundle_id: {bundle_id}"}

    ingest_res: Dict[str, Any] = {"ingested_files": 0, "updated_bundles": [], "quarantined": [], "skipped": 0}
    if ingest_downloads:
        ingest_res = ingest_downloads_patches(paths, target_bundle_id=bundle_id)

    meta = json.loads((bdir / "meta.json").read_text(encoding="utf-8"))
    comments_obj = load_comments(bdir, bundle_id)

    if ingest_res["ingested_files"] > 0:
        view_html, _ = render_bundle_view_html(bdir, meta, comments_obj, qlmd_bin=paths.get("qlmd_bin"))
        atomic_write_text(bdir / "view.html", view_html)
        rebuild_global_shelf(paths)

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
) -> Tuple[int, Dict[str, Any]]:
    bdir = validate_bundle_id(bundle_id, paths["reports_root"])
    if bdir is None or not (bdir / "meta.json").is_file():
        return 1, {"ok": False, "error": f"Invalid or missing bundle_id: {bundle_id}"}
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
    view_html, _ = render_bundle_view_html(bdir, meta, comments_obj, qlmd_bin=paths.get("qlmd_bin"))
    atomic_write_text(bdir / "view.html", view_html)
    rebuild_global_shelf(paths)
    return 0, {"ok": True, "bundle_id": bundle_id, "status": target_status}
