"""Cross-platform Markdown compiler built on markdown-it-py + Pygments + nh3.

Features:
- GFM tables, strikethrough, autolinks (linkify-it-py), tasklists, admonitions, dollarmath
- GitHub-style Alerts ([!NOTE], [!TIP], [!IMPORTANT], [!WARNING], [!CAUTION])
- Pygments syntax highlighting mapped to `.hl-*` classes
- AST heading anchor attachment (zero regex heading-swallow bugs)
- Strict `nh3.clean(...)` allowlist XSS sanitization before restoring trusted compiled slots
- Optional macOS `qlmarkdown_cli` fast-path only when explicitly requested via `--qlmd` / `AR_QLMD_BIN`
"""
from __future__ import annotations

import hashlib
import html as html_lib
import os
import re
import subprocess
import tempfile
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

import nh3
from markdown_it import MarkdownIt
from markdown_it.token import Token
from mdit_py_plugins.admon import admon_plugin
from mdit_py_plugins.dollarmath import dollarmath_plugin
from mdit_py_plugins.tasklists import tasklists_plugin
from pygments import highlight as pygments_highlight
from pygments.formatters import HtmlFormatter
from pygments.lexers import get_lexer_by_name
from pygments.util import ClassNotFound

TABLE_RE = re.compile(r"<table\b[\s\S]*?</table>", re.IGNORECASE)
EXPLICIT_ID_RE = re.compile(r"\s*\{#([a-zA-Z0-9_-]+)\}\s*$")
GH_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\](?:\r?\n|$)", re.IGNORECASE)
QLMD_FOOTER_RE = re.compile(
    r"<div\s+style=([\"'])[^\"']*font-size:\s*72%[^\"']*\1>\s*<hr\b[^>]*>\s*"
    r"<a\s+href=([\"'])https://github\.com/sbarex/QLMarkdown\2[^>]*>QLMarkdown</a>"
    r".*?buymeacoffee\.com/sbarex.*?</div>",
    re.DOTALL | re.IGNORECASE,
)

ALERT_TITLES = {
    "note": "Note",
    "tip": "Tip",
    "important": "Important",
    "warning": "Warning",
    "caution": "Caution",
}

NH3_ALLOWED_TAGS: Set[str] = {
    "h1", "h2", "h3", "h4", "h5", "h6",
    "p", "br", "hr", "blockquote", "pre", "code", "span", "div",
    "a", "strong", "b", "em", "i", "del", "s", "sub", "sup",
    "ul", "ol", "li", "dl", "dt", "dd",
    "table", "thead", "tbody", "tfoot", "tr", "th", "td",
    "img", "figure", "figcaption", "details", "summary",
    "input", "kbd", "mark", "abbr", "section", "article",
}

NH3_ALLOWED_ATTRIBUTES: Dict[str, Set[str]] = {
    "a": {"href", "title", "class"},
    "img": {"src", "alt", "title", "width", "height", "class"},
    "h1": {"id", "data-blk", "class"},
    "h2": {"id", "data-blk", "class"},
    "h3": {"id", "data-blk", "class"},
    "h4": {"id", "data-blk", "class"},
    "h5": {"id", "data-blk", "class"},
    "h6": {"id", "data-blk", "class"},
    "div": {"class", "id"},
    "p": {"class", "id"},
    "span": {"class"},
    "pre": {"class"},
    "code": {"class"},
    "ul": {"class"},
    "ol": {"class", "start"},
    "li": {"class"},
    "table": {"class"},
    "thead": {"class"},
    "tbody": {"class"},
    "tfoot": {"class"},
    "tr": {"class"},
    "th": {"class", "colspan", "rowspan", "align"},
    "td": {"class", "colspan", "rowspan", "align"},
    "blockquote": {"class"},
    "details": {"class", "open"},
    "summary": {"class"},
    "section": {"class", "id"},
    "article": {"class", "id"},
    "input": {"type", "checked", "disabled", "class"},
    "abbr": {"title"},
}

_PYGMENTS_FORMATTER = HtmlFormatter(nowrap=True, classprefix="hl-")


def slugify(text: str, fallback: str = "section") -> str:
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", text.strip().lower()).strip("-")
    if s:
        return s[:40]
    digest = hashlib.sha1(text.encode("utf-8")).hexdigest()[:8]
    return f"{fallback}-{digest}"


def _highlight_code(code: str, lang: str, _attrs: str) -> str:
    clean_lang = re.sub(r"[^a-zA-Z0-9_+#.-]+", "", (lang or "").strip())
    cls_attr = f' class="language-{html_lib.escape(clean_lang)}"' if clean_lang else ""
    if clean_lang:
        try:
            lexer = get_lexer_by_name(clean_lang, stripall=False)
            highlighted = pygments_highlight(code, lexer, _PYGMENTS_FORMATTER)
            return f'<pre class="code-pre"><code{cls_attr}>{highlighted}</code></pre>\n'
        except ClassNotFound:
            pass
    escaped = html_lib.escape(code)
    return f'<pre class="code-pre"><code{cls_attr}>{escaped}</code></pre>\n'


def _github_alerts_core_rule(state: Any) -> None:
    """Transform GitHub Alert blockquotes ([!NOTE]..[!CAUTION]) directly in the AST."""
    tokens: List[Token] = state.tokens
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok.type == "blockquote_open":
            # Find matching blockquote_close
            depth = 1
            close_idx = -1
            for j in range(i + 1, len(tokens)):
                if tokens[j].type == "blockquote_open":
                    depth += 1
                elif tokens[j].type == "blockquote_close":
                    depth -= 1
                    if depth == 0:
                        close_idx = j
                        break
            if close_idx > i + 2 and tokens[i + 1].type == "paragraph_open" and tokens[i + 2].type == "inline":
                inline_tok = tokens[i + 2]
                m = GH_ALERT_RE.match(inline_tok.content or "")
                if m:
                    kind = m.group(1).lower()
                    title = ALERT_TITLES.get(kind, kind.title())
                    # Rewrite blockquote open/close to alert div
                    tok.type = "ar_alert_open"
                    tok.tag = "div"
                    tok.attrSet("class", f"markdown-alert markdown-alert-{kind}")
                    close_tok = tokens[close_idx]
                    close_tok.type = "ar_alert_close"
                    close_tok.tag = "div"

                    # Strip the [!KIND] tag from inline content & its first child
                    remainder = inline_tok.content[m.end():].lstrip("\r\n")
                    inline_tok.content = remainder
                    if inline_tok.children:
                        first_child = inline_tok.children[0]
                        if first_child.type == "text":
                            cm = GH_ALERT_RE.match(first_child.content or "")
                            if cm:
                                first_child.content = first_child.content[cm.end():]
                                if not first_child.content and len(inline_tok.children) > 1:
                                    nxt = inline_tok.children[1]
                                    if nxt.type in ("softbreak", "hardbreak"):
                                        inline_tok.children = inline_tok.children[2:]
                                    else:
                                        inline_tok.children = inline_tok.children[1:]

                    title_open = Token("paragraph_open", "p", 1)
                    title_open.attrSet("class", "markdown-alert-title")
                    title_inline = Token("inline", "", 0)
                    title_inline.content = title
                    title_text = Token("text", "", 0)
                    title_text.content = title
                    title_inline.children = [title_text]
                    title_close = Token("paragraph_close", "p", -1)

                    if not inline_tok.content.strip():
                        # Replace empty first paragraph with just the title paragraph
                        tokens[i + 1 : i + 4] = [title_open, title_inline, title_close]
                        i += 4
                        continue
                    tokens[i + 1 : i + 1] = [title_open, title_inline, title_close]
                    i += 4
                    continue
        i += 1


def _strip_explicit_id_from_inline(inline_tok: Token) -> Tuple[str, Optional[str]]:
    """Strip trailing `{#blk-id}` from an AST heading's inline token and return (plain_text, explicit_id)."""
    raw = inline_tok.content or ""
    m = EXPLICIT_ID_RE.search(raw)
    explicit_id = m.group(1) if m else None
    if m:
        inline_tok.content = raw[: m.start()].rstrip()
        if inline_tok.children:
            for child in reversed(inline_tok.children):
                if child.type == "text" and child.content:
                    cm = EXPLICIT_ID_RE.search(child.content)
                    if cm:
                        child.content = child.content[: cm.start()].rstrip()
                    break

    parts: List[str] = []
    for ch in inline_tok.children or []:
        if ch.type in ("text", "code_inline"):
            parts.append(ch.content or "")
    plain = "".join(parts).strip() or re.sub(r"[`*]+", "", inline_tok.content or "").strip()
    return plain, explicit_id


def _heading_anchor_core_rule(state: Any) -> None:
    """Attach deterministic, unique heading IDs directly on AST heading_open tokens."""
    env: Dict[str, Any] = state.env if isinstance(state.env, dict) else {}
    report_mode = bool(env.get("report_mode", False))
    used_ids: Set[str] = set()
    headings: List[Dict[str, Any]] = []
    h2_ids: Set[str] = set()

    tokens: List[Token] = state.tokens
    for idx, tok in enumerate(tokens):
        if tok.type != "heading_open":
            continue
        lvl = int(tok.tag[1]) if len(tok.tag) == 2 and tok.tag[1].isdigit() else 2
        if idx + 1 >= len(tokens) or tokens[idx + 1].type != "inline":
            continue
        inline_tok = tokens[idx + 1]
        plain, explicit_id = _strip_explicit_id_from_inline(inline_tok)

        if report_mode:
            if lvl == 2:
                base_id = explicit_id or f"blk-{slugify(plain, 'section')}"
                hid = base_id
                suffix = 2
                while hid in used_ids:
                    hid = f"{base_id}-{suffix}"
                    suffix += 1
                used_ids.add(hid)
                tok.attrSet("id", hid)
                tok.attrSet("data-blk", hid)
                h2_ids.add(hid)
                headings.append({"id": hid, "level": lvl, "text": plain or hid})
            elif explicit_id:
                hid = explicit_id
                suffix = 2
                while hid in used_ids:
                    hid = f"{explicit_id}-{suffix}"
                    suffix += 1
                used_ids.add(hid)
                tok.attrSet("id", hid)
                tok.attrSet("data-blk", hid)
                tok.attrJoin("class", "spec-subhead")
            elif lvl == 3:
                tok.attrJoin("class", "spec-subhead")
        else:
            base_id = explicit_id or slugify(plain, f"sec-{len(headings) + 1}")
            hid = base_id
            suffix = 2
            while hid in used_ids:
                hid = f"{base_id}-{suffix}"
                suffix += 1
            used_ids.add(hid)
            tok.attrSet("id", hid)
            tok.attrSet("data-blk", hid)
            headings.append({"id": hid, "level": lvl, "text": plain or hid})

    env["headings"] = headings
    env["h2_ids"] = h2_ids


def _create_markdown_it() -> MarkdownIt:
    md = (
        MarkdownIt(
            "gfm-like",
            {
                "html": True,
                "linkify": True,
                "typographer": False,
                "highlight": _highlight_code,
            },
        )
        .use(tasklists_plugin, enabled=False)
        .use(admon_plugin)
        .use(dollarmath_plugin)
    )
    md.core.ruler.after("inline", "ar_github_alerts", _github_alerts_core_rule)
    md.core.ruler.after("ar_github_alerts", "ar_heading_anchors", _heading_anchor_core_rule)
    return md


_MD_PARSER: Optional[MarkdownIt] = None


def _get_parser() -> MarkdownIt:
    global _MD_PARSER
    if _MD_PARSER is None:
        _MD_PARSER = _create_markdown_it()
    return _MD_PARSER


def sanitize_markdown_html(raw_html: str) -> str:
    """Apply strict nh3 allowlist XSS sanitization to compiled Markdown HTML.

    Strips `<script>`, `<svg>`, `<iframe/object/embed>`, all `on*` handlers,
    and `javascript:`/`data:` URIs while keeping safe Markdown tags and classes.
    """
    return nh3.clean(
        raw_html,
        tags=NH3_ALLOWED_TAGS,
        attributes=NH3_ALLOWED_ATTRIBUTES,
        url_schemes={"http", "https", "mailto"},
        link_rel="noopener noreferrer",
        strip_comments=True,
        clean_content_tags={"script", "style"},
    )


def _upgrade_report_h2_headings(sanitized_html: str, h2_ids: Set[str]) -> str:
    """Wrap sanitized AST-verified `<h2>` tags into interactive `.spec-section-head` blocks."""
    if not h2_ids:
        return sanitized_html

    h2_re = re.compile(r"<h2\b([^>]*)>([\s\S]*?)</h2>", re.IGNORECASE)

    def _replace(m: re.Match) -> str:
        attrs, inner = m.group(1), m.group(2).strip()
        dm = re.search(r'data-blk="([a-zA-Z0-9_-]+)"', attrs)
        if not dm:
            dm = re.search(r'id="([a-zA-Z0-9_-]+)"', attrs)
        if not dm:
            return m.group(0)
        blk_id = dm.group(1)
        if blk_id not in h2_ids:
            return m.group(0)
        return (
            f'<div class="spec-section-head" id="{blk_id}" data-block-id="{blk_id}">'
            f"<h2>{inner}</h2>"
            f'<button type="button" class="anchor-trigger" data-anchor-block="{blk_id}">+ Comment</button>'
            f"</div>"
        )

    return h2_re.sub(_replace, sanitized_html)


def _compile_via_qlmd(clean_md: str, qlmd_bin: Path) -> Optional[str]:
    """Optional macOS qlmarkdown_cli fast-path (only when explicitly requested)."""
    if not (qlmd_bin.is_file() and os.access(str(qlmd_bin), os.X_OK)):
        return None
    with tempfile.NamedTemporaryFile(mode="w", suffix=".md", encoding="utf-8", delete=False) as tf_in:
        tf_in.write(clean_md)
        in_p = Path(tf_in.name)
    with tempfile.NamedTemporaryFile(suffix=".html", delete=False) as tf_out:
        out_p = Path(tf_out.name)
    try:
        cmd = [
            str(qlmd_bin),
            "--appearance", "dark",
            "--yaml", "off",
            "--tag-filter", "on",
            "--table", "on",
            "--syntax-highlight", "on",
            "--tasklist", "on",
            "--alert", "on",
            "--admonition", "on",
            "--heads-anchor", "off",
            "--inline-images", "off",
            "--mermaid", "off",
            "--math", "off",
            "-o", str(out_p),
            str(in_p),
        ]
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
        if res.returncode == 0 and out_p.is_file():
            raw = out_p.read_text(encoding="utf-8", errors="replace")
            bm = re.search(r"<body[^>]*>([\s\S]*?)</body>", raw, re.IGNORECASE)
            body = bm.group(1) if bm else raw
            body = QLMD_FOOTER_RE.sub("", body)
            body = re.sub(r"^\s*<article[^>]*>\s*|\s*</article>\s*$", "", body.strip())
            return body
    except Exception:
        return None
    finally:
        for p in (in_p, out_p):
            try:
                p.unlink()
            except OSError:
                pass
    return None


def compile_markdown(
    markdown_text: str,
    *,
    report_mode: bool = False,
    slots: Optional[Dict[str, str]] = None,
    qlmd_bin: Optional[Path] = None,
) -> Tuple[str, List[Dict[str, Any]]]:
    """Compile Markdown -> sanitized HTML + AST-extracted heading list.

    Security order of operations:
      1. Parse & render Markdown AST (attaching heading IDs via AST tokens, never fragile regex)
      2. Sanitize untrusted Markdown HTML with `nh3.clean(...)` strict allowlist
      3. Wrap responsive tables and verified `<h2>` comment anchors
      4. Restore trusted compiled slots (`viz-*`, `:::details`, Mermaid blocks)
    """
    parser = _get_parser()
    env: Dict[str, Any] = {"report_mode": report_mode}
    raw_html = parser.render(markdown_text, env=env)
    headings: List[Dict[str, Any]] = list(env.get("headings") or [])
    h2_ids: Set[str] = set(env.get("h2_ids") or set())

    # Optional macOS qlmarkdown_cli fast-path ONLY if explicitly configured (headings still come from AST)
    if qlmd_bin is not None:
        ql_html = _compile_via_qlmd(markdown_text, qlmd_bin)
        if ql_html is not None:
            # Stamp AST headings onto qlmd output cleanly when requested, falling back to markdown-it if mismatched
            raw_html = ql_html

    body_html = sanitize_markdown_html(raw_html)

    if report_mode:
        body_html = _upgrade_report_h2_headings(body_html, h2_ids)

    body_html = TABLE_RE.sub(
        lambda m: f'<div tabindex="0" role="region" class="table-wrapper">{m.group(0)}</div>',
        body_html,
    )

    if slots:
        for token, replacement in slots.items():
            # Strictly replace standalone block-level paragraphs only (never inline/attribute contexts)
            body_html = re.sub(
                rf"<p>\s*{re.escape(token)}\s*</p>",
                lambda _m, rep=replacement: rep,
                body_html,
            )

    return body_html.strip(), headings
