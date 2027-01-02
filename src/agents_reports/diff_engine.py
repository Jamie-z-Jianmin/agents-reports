"""Two-Pass Block IR extractor & diff engine (Pass 1 exact anchor/hash + Pass 2 3-gram Jaccard LCS).

Zero external dependencies. Mirrors the client-side diff algorithm used in view.js so
compile-time `stillToJudge` / `gone` alerts and interactive `vA vs vB` diffs stay 100% consistent.
"""
from __future__ import annotations

import difflib
import hashlib
import re
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

_WS_RE = re.compile(r"\s+")
_TOKEN_RE = re.compile(r"[\u4e00-\u9fff]|[^\s\w\u4e00-\u9fff]+|\w+|\s+")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})([A-Za-z0-9_-]*)(.*)$")
_HEADING_RE = re.compile(r"^(#{2,6})\s+(.+?)\s*$")
_EXPLICIT_ID_RE = re.compile(r"\s*\{#([a-zA-Z0-9_-]+)\}\s*$")


def _norm_text(raw: str) -> str:
    return _WS_RE.sub(" ", (raw or "").strip()).lower()


def _norm_hash(raw: str) -> str:
    return hashlib.sha256(_norm_text(raw).encode("utf-8")).hexdigest()[:16]


def _trigrams(raw: str) -> Set[str]:
    s = _norm_text(raw)
    if not s:
        return set()
    if len(s) < 3:
        return {s}
    return {s[i : i + 3] for i in range(len(s) - 2)}


def _jaccard_sets(ta: Set[str], tb: Set[str], min_threshold: float = 0.0) -> float:
    if not ta and not tb:
        return 1.0
    if not ta or not tb:
        return 0.0
    la, lb = len(ta), len(tb)
    if min_threshold > 0.0:
        min_l, max_l = (la, lb) if la <= lb else (lb, la)
        if min_l < min_threshold * max_l:
            return 0.0
    inter = len(ta & tb)
    union = la + lb - inter
    return inter / union if union else 0.0


def trigram_jaccard(a: str, b: str) -> float:
    return _jaccard_sets(_trigrams(a), _trigrams(b))


def extract_blocks_ir(
    raw_md: str,
    *,
    frontmatter: Dict[str, Any],
    decisions: List[Dict[str, Any]],
    headings: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Extract deterministic structural blocks_ir from a report version's Markdown + frontmatter."""
    blocks: List[Dict[str, Any]] = []

    # 1. TL;DR block
    tldr_lines = [str(x).strip() for x in (frontmatter.get("tldr") or []) if str(x).strip()]
    tldr_text = "\n".join(tldr_lines)
    blocks.append({
        "block_id": "blk-tldr",
        "kind": "tldr",
        "heading_path": "Summary",
        "title": str(frontmatter.get("title") or "Summary"),
        "text": tldr_text,
        "norm_hash": _norm_hash(tldr_text),
    })

    # 2. Decision cards (stable decision_id anchor)
    for d in decisions or []:
        did = str(d.get("id") or "")
        opts_txt = " | ".join(f"{o.get('value')}:{o.get('label')}" for o in (d.get("options") or []))
        d_text = f"{d.get('title') or ''}\n{opts_txt}\n{d.get('note') or ''}".strip()
        blocks.append({
            "block_id": f"dec:{did}",
            "decision_id": did,
            "kind": "decision",
            "heading_path": "Decisions",
            "title": str(d.get("title") or did),
            "text": d_text,
            "norm_hash": _norm_hash(d_text),
        })

    # Strip frontmatter before scanning body sections
    body = raw_md or ""
    if body.startswith("---\n") or body.startswith("---\r\n"):
        end_m = re.search(r"\r?\n---\r?\n", body[4:])
        if end_m:
            body = body[4 + end_m.end() :]

    heading_id_by_title: Dict[str, str] = {}
    heading_order: List[Tuple[str, str]] = []
    for h in headings or []:
        hid = str(h.get("id") or "")
        htxt = str(h.get("text") or "").strip()
        if hid:
            heading_order.append((hid, htxt))
            heading_id_by_title[_norm_text(htxt)] = hid

    cur_id = "blk-intro"
    cur_title = "Intro"
    cur_lines: List[str] = []
    h_idx = 0

    def _flush_section() -> None:
        nonlocal cur_lines
        txt = "\n".join(cur_lines).strip()
        if not txt and cur_id == "blk-intro":
            cur_lines = []
            return
        kind = "prose"
        if "```mermaid" in txt.lower():
            kind = "mermaid"
        elif "```viz-ab" in txt.lower():
            kind = "viz-ab"
        elif "\n| " in txt or txt.startswith("| "):
            kind = "table"
        combined = f"{cur_title}\n{txt}".strip()
        blocks.append({
            "block_id": cur_id,
            "kind": kind,
            "heading_path": cur_title,
            "title": cur_title,
            "text": txt,
            "norm_hash": _norm_hash(combined),
        })
        cur_lines = []

    lines = body.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        fm = _FENCE_OPEN_RE.match(line)
        if fm:
            fchar, flen = fm.group(1)[0], len(fm.group(1))
            cur_lines.append(line)
            i += 1
            while i < n:
                cur_lines.append(lines[i])
                if re.match(rf"^\s*{re.escape(fchar)}{{{flen},}}\s*$", lines[i]):
                    i += 1
                    break
                i += 1
            continue

        # Skip :::decision blocks (already captured with stable decision_id)
        if line.startswith(":::decision{"):
            i += 1
            while i < n and lines[i].strip() != ":::":
                i += 1
            i += 1
            continue

        hm = _HEADING_RE.match(line)
        if hm:
            _flush_section()
            raw_t = hm.group(2).strip()
            exp_m = _EXPLICIT_ID_RE.search(raw_t)
            clean_t = _EXPLICIT_ID_RE.sub("", raw_t).strip()
            if exp_m:
                cur_id = exp_m.group(1)
            elif _norm_text(clean_t) in heading_id_by_title:
                cur_id = heading_id_by_title[_norm_text(clean_t)]
            elif h_idx < len(heading_order):
                cur_id = heading_order[h_idx][0]
            else:
                cur_id = f"blk-sec-{len(blocks) + 1}"
            h_idx += 1
            cur_title = clean_t
            i += 1
            continue

        cur_lines.append(line)
        i += 1

    _flush_section()
    return blocks


def _lcs_pairs(pairs: List[Tuple[int, int, float]]) -> List[Tuple[int, int, float]]:
    """Order-preserving max-weight matching between old and new indices in O(E log U) via Fenwick max tree."""
    if not pairs:
        return []
    by_old: Dict[int, List[Tuple[int, float]]] = {}
    ni_set: Set[int] = set()
    for oi, ni, score in pairs:
        by_old.setdefault(oi, []).append((ni, score))
        ni_set.add(ni)
    sorted_nis = sorted(ni_set)
    ni_rank = {ni: idx + 1 for idx, ni in enumerate(sorted_nis)}
    size = len(sorted_nis)
    # Fenwick tree storing (best_score, node_idx) for prefix ranks 1..r
    bit_score = [0.0] * (size + 1)
    bit_node = [-1] * (size + 1)

    def _query(r: int) -> Tuple[float, int]:
        best_s = 0.0
        best_n = -1
        while r > 0:
            if bit_score[r] > best_s:
                best_s = bit_score[r]
                best_n = bit_node[r]
            r -= r & -r
        return best_s, best_n

    def _update(r: int, score: float, node_id: int) -> None:
        while r <= size:
            if score > bit_score[r]:
                bit_score[r] = score
                bit_node[r] = node_id
            r += r & -r

    nodes: List[Tuple[int, int, float, int]] = []  # (oi, ni, sc, prev_node_idx)
    overall_best_score = 0.0
    overall_best_node = -1

    for oi in sorted(by_old.keys()):
        staged: List[Tuple[int, float, int]] = []
        for ni, sc in by_old[oi]:
            rk = ni_rank[ni]
            prev_s, prev_n = _query(rk - 1)
            cand_s = prev_s + sc
            node_id = len(nodes)
            nodes.append((oi, ni, sc, prev_n))
            staged.append((rk, cand_s, node_id))
            if cand_s > overall_best_score:
                overall_best_score = cand_s
                overall_best_node = node_id
        for rk, cand_s, node_id in staged:
            _update(rk, cand_s, node_id)

    res: List[Tuple[int, int, float]] = []
    cur = overall_best_node
    while cur >= 0:
        oi, ni, sc, prev_n = nodes[cur]
        res.append((oi, ni, sc))
        cur = prev_n
    res.reverse()
    return res


def _inline_word_diff(old_line: str, new_line: str) -> Tuple[List[Dict[str, str]], List[Dict[str, str]]]:
    """Compute token-level inline diff spans for a replaced line pair (handles CJK + Latin + Markdown tables)."""
    otoks = _TOKEN_RE.findall(old_line)
    ntoks = _TOKEN_RE.findall(new_line)
    if len(otoks) + len(ntoks) > 400:
        return ([{"op": "del", "text": old_line}], [{"op": "ins", "text": new_line}])
    sm = difflib.SequenceMatcher(None, otoks, ntoks, autojunk=False)
    old_spans: List[Dict[str, str]] = []
    new_spans: List[Dict[str, str]] = []
    for tag, i1, i2, j1, j2 in sm.get_opcodes():
        if tag == "equal":
            txt = "".join(otoks[i1:i2])
            if txt:
                old_spans.append({"op": "eq", "text": txt})
                new_spans.append({"op": "eq", "text": txt})
        elif tag in ("delete", "replace"):
            ot = "".join(otoks[i1:i2])
            if ot:
                old_spans.append({"op": "del", "text": ot})
            if tag == "replace":
                nt = "".join(ntoks[j1:j2])
                if nt:
                    new_spans.append({"op": "ins", "text": nt})
        elif tag == "insert":
            nt = "".join(ntoks[j1:j2])
            if nt:
                new_spans.append({"op": "ins", "text": nt})
    return old_spans, new_spans


def compute_fine_hunks(
    old_text: str,
    new_text: str,
    *,
    context_lines: int = 1,
    max_hunks: int = 18,
    max_lines: int = 140,
) -> List[Dict[str, Any]]:
    """Compute focused line+word hunks so table cell edits and long prose edits never suffer 0%-signal truncation."""
    old_lines = (old_text or "").splitlines()
    new_lines = (new_text or "").splitlines()
    if old_lines == new_lines:
        return []
    sm = difflib.SequenceMatcher(None, old_lines, new_lines, autojunk=False)
    hunks: List[Dict[str, Any]] = []
    emitted_lines = 0
    for group in sm.get_grouped_opcodes(context_lines):
        if len(hunks) >= max_hunks or emitted_lines >= max_lines:
            break
        old_start = group[0][1] + 1
        new_start = group[0][3] + 1
        rows: List[Dict[str, Any]] = []
        for tag, i1, i2, j1, j2 in group:
            if emitted_lines >= max_lines:
                break
            if tag == "equal":
                for k in range(i1, i2):
                    rows.append({"kind": "ctx", "old_ln": k + 1, "new_ln": j1 + (k - i1) + 1, "text": old_lines[k]})
                    emitted_lines += 1
                    if emitted_lines >= max_lines:
                        break
            elif tag == "delete":
                for k in range(i1, i2):
                    rows.append({"kind": "del", "old_ln": k + 1, "spans": [{"op": "del", "text": old_lines[k]}]})
                    emitted_lines += 1
                    if emitted_lines >= max_lines:
                        break
            elif tag == "insert":
                for k in range(j1, j2):
                    rows.append({"kind": "ins", "new_ln": k + 1, "spans": [{"op": "ins", "text": new_lines[k]}]})
                    emitted_lines += 1
                    if emitted_lines >= max_lines:
                        break
            elif tag == "replace":
                olen = i2 - i1
                nlen = j2 - j1
                paired = min(olen, nlen)
                for p in range(paired):
                    o_sp, n_sp = _inline_word_diff(old_lines[i1 + p], new_lines[j1 + p])
                    rows.append({"kind": "del", "old_ln": i1 + p + 1, "spans": o_sp})
                    rows.append({"kind": "ins", "new_ln": j1 + p + 1, "spans": n_sp})
                    emitted_lines += 2
                    if emitted_lines >= max_lines:
                        break
                for p in range(paired, olen):
                    if emitted_lines >= max_lines:
                        break
                    rows.append({"kind": "del", "old_ln": i1 + p + 1, "spans": [{"op": "del", "text": old_lines[i1 + p]}]})
                    emitted_lines += 1
                for p in range(paired, nlen):
                    if emitted_lines >= max_lines:
                        break
                    rows.append({"kind": "ins", "new_ln": j1 + p + 1, "spans": [{"op": "ins", "text": new_lines[j1 + p]}]})
                    emitted_lines += 1
        if rows:
            hunks.append({"old_start": old_start, "new_start": new_start, "rows": rows})
    return hunks


def diff_blocks_ir(
    old_blocks: Sequence[Dict[str, Any]],
    new_blocks: Sequence[Dict[str, Any]],
    *,
    annotated_block_ids: Optional[Set[str]] = None,
    annotated_quotes: Optional[Dict[str, List[str]]] = None,
    jaccard_threshold: float = 0.50,
) -> Dict[str, Any]:
    """Two-Pass Block IR diff.

    Pass 1: Exact `decision_id`, exact `block_id` (when same kind), or exact `norm_hash`.
    Pass 2: Character 3-gram Jaccard >= 0.50 with order-preserving LCS pairing.
    `gone` is flagged ONLY when an old block was annotated/marked/unresolved AND has no match in Pass 1/2
    and none of its annotated quotes appear in the new version's full text.
    """
    ann_ids = set(annotated_block_ids or set())
    ann_quotes = annotated_quotes or {}
    old_list = list(old_blocks or [])
    new_list = list(new_blocks or [])

    matched_old: Dict[int, Tuple[int, str, float]] = {}  # oi -> (ni, status, score)
    used_new: Set[int] = set()

    # Pass 1a: exact decision_id or exact block_id
    new_by_dec: Dict[str, int] = {}
    new_by_id: Dict[str, int] = {}
    for ni, nb in enumerate(new_list):
        if nb.get("decision_id"):
            new_by_dec[str(nb["decision_id"])] = ni
        bid = str(nb.get("block_id") or "")
        if bid and bid not in new_by_id:
            new_by_id[bid] = ni

    for oi, ob in enumerate(old_list):
        did = str(ob.get("decision_id") or "")
        if did and did in new_by_dec and new_by_dec[did] not in used_new:
            ni = new_by_dec[did]
            st = "unchanged" if ob.get("norm_hash") == new_list[ni].get("norm_hash") else "modified"
            matched_old[oi] = (ni, st, 1.0)
            used_new.add(ni)
            continue
        bid = str(ob.get("block_id") or "")
        if bid and bid in new_by_id and new_by_id[bid] not in used_new:
            ni = new_by_id[bid]
            nb = new_list[ni]
            # Pass-1a norm_hash short-circuit: skip trigram computation completely for identical blocks
            if ob.get("norm_hash") and ob.get("norm_hash") == nb.get("norm_hash"):
                matched_old[oi] = (ni, "unchanged", 1.0)
                used_new.add(ni)
                continue
            same_title = bool(_norm_text(str(ob.get("title") or "")) and _norm_text(str(ob.get("title") or "")) == _norm_text(str(nb.get("title") or "")))
            sim = trigram_jaccard(
                f"{ob.get('title', '')}\n{ob.get('text', '')}",
                f"{nb.get('title', '')}\n{nb.get('text', '')}",
            )
            is_positional = bid.startswith("blk-sec-")
            if bid in ("blk-tldr", "blk-decisions") or same_title or not is_positional or sim >= 0.25:
                matched_old[oi] = (ni, "modified", round(sim, 3))
                used_new.add(ni)

    # Pass 1b: exact norm_hash (handles renamed/moved headings with identical body)
    new_by_hash: Dict[str, List[int]] = {}
    for ni, nb in enumerate(new_list):
        if ni not in used_new and nb.get("norm_hash"):
            new_by_hash.setdefault(str(nb["norm_hash"]), []).append(ni)

    for oi, ob in enumerate(old_list):
        if oi in matched_old:
            continue
        nh = str(ob.get("norm_hash") or "")
        cands = [ni for ni in new_by_hash.get(nh, []) if ni not in used_new]
        if cands:
            ni = cands[0]
            matched_old[oi] = (ni, "unchanged", 1.0)
            used_new.add(ni)

    # Pass 2: fuzzy 3-gram Jaccard >= threshold + order-preserving LCS (hoisted trigram sets)
    unmatched_old = [oi for oi in range(len(old_list)) if oi not in matched_old]
    unmatched_new = [ni for ni in range(len(new_list)) if ni not in used_new]
    old_tg: Dict[int, Tuple[Set[str], Set[str]]] = {
        oi: (
            _trigrams(f"{old_list[oi].get('title', '')}\n{old_list[oi].get('text', '')}"),
            _trigrams(str(old_list[oi].get("text") or "")),
        )
        for oi in unmatched_old
    }
    new_tg: Dict[int, Tuple[Set[str], Set[str]]] = {
        ni: (
            _trigrams(f"{new_list[ni].get('title', '')}\n{new_list[ni].get('text', '')}"),
            _trigrams(str(new_list[ni].get("text") or "")),
        )
        for ni in unmatched_new
    }
    fuzzy_cands: List[Tuple[int, int, float]] = []
    for oi in unmatched_old:
        ob = old_list[oi]
        o_is_dec = ob.get("kind") == "decision"
        o_full_tg, o_body_tg = old_tg[oi]
        for ni in unmatched_new:
            nb = new_list[ni]
            if o_is_dec and nb.get("kind") != "decision":
                continue
            n_full_tg, n_body_tg = new_tg[ni]
            sc = max(
                _jaccard_sets(o_full_tg, n_full_tg, jaccard_threshold),
                _jaccard_sets(o_body_tg, n_body_tg, jaccard_threshold),
            )
            if sc >= jaccard_threshold:
                fuzzy_cands.append((oi, ni, sc))

    for oi, ni, sc in _lcs_pairs(fuzzy_cands):
        if oi not in matched_old and ni not in used_new:
            matched_old[oi] = (ni, "modified", round(sc, 3))
            used_new.add(ni)

    # Full normalized new text for TextQuote rescue before raising `gone`
    new_full_norm = _norm_text("\n".join(f"{b.get('title', '')}\n{b.get('text', '')}" for b in new_list))

    items: List[Dict[str, Any]] = []
    gone_blocks: List[Dict[str, Any]] = []
    counts = {"unchanged": 0, "modified": 0, "added": 0, "removed": 0, "gone": 0}

    for oi, ob in enumerate(old_list):
        if oi in matched_old:
            ni, st, sc = matched_old[oi]
            nb = new_list[ni]
            counts[st] += 1
            otxt = ob.get("text") or ""
            ntxt = nb.get("text") or ""
            hunks = compute_fine_hunks(otxt, ntxt) if st == "modified" else []
            items.append({
                "status": st,
                "score": sc,
                "old_block_id": ob.get("block_id"),
                "new_block_id": nb.get("block_id"),
                "kind": nb.get("kind") or ob.get("kind"),
                "old_title": ob.get("title") or "",
                "new_title": nb.get("title") or "",
                "old_text": otxt,
                "new_text": ntxt,
                "hunks": hunks,
                "gone": False,
            })
        else:
            bid = str(ob.get("block_id") or "")
            is_annotated = bid in ann_ids or (ob.get("decision_id") and f"dec:{ob['decision_id']}" in ann_ids)
            quotes = ann_quotes.get(bid) or []
            rescued_by_quote = bool(
                quotes
                and any(
                    (nq := _norm_text(q))
                    and len(nq) >= 16
                    and new_full_norm.count(nq) == 1
                    for q in quotes
                )
            )
            is_gone = bool(is_annotated and not rescued_by_quote)
            counts["removed"] += 1
            entry = {
                "status": "removed",
                "score": 0.0,
                "old_block_id": bid,
                "new_block_id": None,
                "kind": ob.get("kind"),
                "old_title": ob.get("title") or "",
                "new_title": "",
                "old_text": ob.get("text") or "",
                "new_text": "",
                "gone": is_gone,
            }
            items.append(entry)
            if is_gone:
                counts["gone"] += 1
                gone_blocks.append(entry)

    for ni, nb in enumerate(new_list):
        if ni not in used_new:
            counts["added"] += 1
            items.append({
                "status": "added",
                "score": 0.0,
                "old_block_id": None,
                "new_block_id": nb.get("block_id"),
                "kind": nb.get("kind"),
                "old_title": "",
                "new_title": nb.get("title") or "",
                "old_text": "",
                "new_text": nb.get("text") or "",
                "gone": False,
            })

    return {
        "counts": counts,
        "items": items,
        "gone_blocks": gone_blocks,
    }
