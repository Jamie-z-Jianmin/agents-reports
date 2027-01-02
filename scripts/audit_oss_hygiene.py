#!/usr/bin/env python3
"""Generic OSS Hygiene Gate for agents-reports.

Scans all workspace files (excluding .git/, .venv/, __pycache__/) and git commit
metadata for:
  1. Hardcoded local home directory paths (/Users/<name>/, /home/<name>/, C:\\Users\\<name>\\)
  2. Local-domain emails (*.local)
  3. Common API keys, tokens, and private keys
  4. Oversized binary assets (> 500 KB)
  5. Optional maintainer-supplied private blocklist patterns via
     `--blocklist-file <path>` or `AR_HYGIENE_BLOCKLIST=<path>` (never committed)

Exit code 0 = clean. Exit code 1 = blocking violations found.
"""
from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
MAX_BINARY_BYTES = 500 * 1024
SKIP_DIRS = {".git", ".venv", "venv", "__pycache__", ".pytest_cache", ".hypothesis", "dist", "build", ".eggs"}

FORBIDDEN_PATTERNS: List[Tuple[str, re.Pattern[str]]] = [
    ("local-macos-home-path", re.compile(r"/Users/(?!<)[A-Za-z0-9._-]+/")),
    ("local-linux-home-path", re.compile(r"/home/(?!<|runner/)[A-Za-z0-9._-]+/")),
    ("local-win-home-path", re.compile(r"[A-Za-z]:\\Users\\(?!<)[A-Za-z0-9._-]+\\")),
    ("local-domain-email", re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.local\b", re.IGNORECASE)),
    ("secret-sk-token", re.compile(r"\bsk-[A-Za-z0-9]{16,}\b")),
    ("secret-api-key", re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b")),
    ("secret-gh-pat", re.compile(r"\bgh[po]_[A-Za-z0-9]{20,}\b")),
    ("secret-private-key", re.compile(r"-----BEGIN (?:RSA |EC |DSA |OPENSSH )?PRIVATE KEY-----")),
]


def load_extra_blocklist(path_str: Optional[str]) -> List[Tuple[str, re.Pattern[str]]]:
    """Load optional local regex rules (one `rule_id:regex` or raw regex per line)."""
    if not path_str:
        return []
    p = Path(path_str).expanduser()
    if not p.is_file():
        raise FileNotFoundError(f"Blocklist file not found: {p}")
    rules: List[Tuple[str, re.Pattern[str]]] = []
    for idx, raw_line in enumerate(p.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if "::" in line:
            rule_id, expr = line.split("::", 1)
            rule_id = rule_id.strip() or f"extra-{idx}"
            expr = expr.strip()
        else:
            rule_id, expr = f"extra-{idx}", line
        rules.append((rule_id, re.compile(expr, re.IGNORECASE)))
    return rules


def is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample[:4096]


def iter_project_files(root: Path) -> List[Path]:
    files: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.endswith(".egg-info")]
        for fn in sorted(filenames):
            p = Path(dirpath) / fn
            if p.is_symlink():
                continue
            files.append(p)
    return files


def scan_files(root: Path, rules: List[Tuple[str, re.Pattern[str]]]) -> List[str]:
    violations: List[str] = []
    for p in iter_project_files(root):
        rel = p.relative_to(root)
        try:
            raw = p.read_bytes()
        except OSError as exc:
            violations.append(f"[IO] {rel}: unable to read ({exc})")
            continue

        if is_binary_bytes(raw):
            if len(raw) > MAX_BINARY_BYTES:
                violations.append(
                    f"[BINARY-SIZE] {rel}: {len(raw)} bytes exceeds {MAX_BINARY_BYTES} byte limit"
                )
            continue

        text = raw.decode("utf-8", errors="replace")
        for line_no, line in enumerate(text.splitlines(), start=1):
            for rule_id, pat in rules:
                m = pat.search(line)
                if m:
                    snippet = line.strip()[:100]
                    violations.append(
                        f"[{rule_id}] {rel}:{line_no} matched '{m.group(0)}' -> {snippet}"
                    )
    return violations


def scan_git_commits(root: Path, rules: List[Tuple[str, re.Pattern[str]]]) -> List[str]:
    violations: List[str] = []
    if not (root / ".git").exists():
        return violations
    try:
        res = subprocess.run(
            ["git", "-C", str(root), "log", "--all", "--format=%H|%an|%ae|%cn|%ce|%s"],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception:
        return violations
    if res.returncode != 0:
        return violations

    for line in res.stdout.splitlines():
        parts = line.split("|", 5)
        if len(parts) < 6:
            continue
        sha, an, ae, cn, ce, subj = parts
        short = sha[:8]
        if not ae or ae.lower().endswith(".local"):
            violations.append(f"[GIT-AUTHOR] commit {short}: disallowed local author email '{an} <{ae}>'")
        if not ce or ce.lower().endswith(".local"):
            violations.append(f"[GIT-COMMITTER] commit {short}: disallowed local committer email '{cn} <{ce}>'")
        for rule_id, pat in rules:
            if pat.search(subj) or pat.search(an) or pat.search(ae) or pat.search(cn) or pat.search(ce):
                violations.append(f"[GIT-META:{rule_id}] commit {short}: disallowed metadata in '{an} <{ae}> | {subj}'")
    return violations


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Generic OSS Hygiene Gate for agents-reports")
    parser.add_argument(
        "--blocklist-file",
        default=os.environ.get("AR_HYGIENE_BLOCKLIST", ""),
        help="Optional local path to extra regex rules (never committed to repo)",
    )
    args = parser.parse_args(argv)

    rules = list(FORBIDDEN_PATTERNS) + load_extra_blocklist(args.blocklist_file or None)
    violations = scan_files(REPO_ROOT, rules) + scan_git_commits(REPO_ROOT, rules)
    if violations:
        print(f"OSS HYGIENE GATE FAILED: {len(violations)} violation(s) detected:\n", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1
    print(f"OSS HYGIENE GATE PASSED: {len(iter_project_files(REPO_ROOT))} files checked, 0 violations.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
