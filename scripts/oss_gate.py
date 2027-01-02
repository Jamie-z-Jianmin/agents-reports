#!/usr/bin/env python3
"""Comprehensive OSS Release & Pre-Push Hygiene Gate for agents-reports.

Checks:
  1. Git tracked file directory/extension allowlist + 500 KB binary size ceiling
  2. Built-in local-path, local-email, secret/private-key scanners + git commit metadata
  3. Residual deprecated-pattern guard with NUL-masking exemption (inspired by clean-room lint gates)
  4. Local Markdown link integrity across root documentation files
  5. Optional `gitleaks` scan when installed on PATH
  6. `--pre-push` fail-closed mode requiring a maintainer-local private denylist
     (`~/.config/agents-reports/private_denylist.txt` or `$AR_HYGIENE_BLOCKLIST` or `--blocklist-file`)

Exit codes: 0 = pass, 1 = violations detected, 2 = missing required pre-push denylist.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

SCRIPT_DIR = Path(__file__).resolve().parent
REPO_ROOT = SCRIPT_DIR.parent
DEFAULT_DENYLIST = Path.home() / ".config" / "agents-reports" / "private_denylist.txt"

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

import audit_oss_hygiene as base_audit  # noqa: E402

ALLOWED_TOP_DIRS = {
    ".github",
    "docs",
    "examples",
    "scripts",
    "src",
    "tests",
}
ALLOWED_ROOT_FILES = {
    ".gitignore",
    "CHANGELOG.md",
    "CONTRIBUTING.md",
    "DESIGN.md",
    "LICENSE",
    "Makefile",
    "README.md",
    "README.zh-CN.md",
    "README.zh-TW.md",
    "SECURITY.md",
    "pyproject.toml",
    "uv.lock",
}
ALLOWED_EXTS = {
    ".css",
    ".html",
    ".js",
    ".json",
    ".lock",
    ".md",
    ".png",
    ".py",
    ".sh",
    ".svg",
    ".toml",
    ".txt",
    ".webp",
    ".yaml",
    ".yml",
    "",
}
DOC_FILES = ("README.md", "README.zh-TW.md", "README.zh-CN.md", "CONTRIBUTING.md", "SECURITY.md")
MD_LINK_RE = re.compile(r"!?\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")

# Residual deprecated-pattern guard (NUL-masking exemptions before checking bare occurrences)
RESIDUAL_RULES: List[Dict[str, object]] = [
    {
        "id": "residual-unsafe-inline-script",
        "pattern": re.compile(r"script-src[^;\n]*'unsafe-inline'"),
        "exempt": [
            re.compile(r"tests/"),
            re.compile(r"scripts/oss_gate\.py"),
            re.compile(r"docs/"),
            re.compile(r"examples/"),
            re.compile(r"README"),
        ],
        "mask": [re.compile(r"never needs 'unsafe-inline'")],
        "message": "script-src must use dynamic SHA-256 hashes, never 'unsafe-inline'",
    },
    {
        "id": "residual-shelf-fetch",
        "pattern": re.compile(r"\bfetch\s*\("),
        "exempt": [],
        "only_paths": ("src/agents_reports/assets/shelf.js", "src/agents_reports/assets/ar_shell.js"),
        "mask": [re.compile(r"//.*$")],
        "message": "shelf.js and ar_shell.js (disk index.html) must remain zero-fetch for file:// purity",
    },
]


def _git_tracked_files(root: Path) -> List[Path]:
    if (root / ".git").exists():
        res = subprocess.run(
            ["git", "-C", str(root), "ls-files", "-z"],
            capture_output=True,
            timeout=10,
        )
        if res.returncode == 0:
            out: List[Path] = []
            for raw in res.stdout.split(b"\x00"):
                if not raw:
                    continue
                p = root / raw.decode("utf-8", errors="replace")
                if p.is_file() and not p.is_symlink():
                    out.append(p)
            return out
    return base_audit.iter_project_files(root)


def check_allowlist_and_sizes(root: Path, files: Sequence[Path]) -> List[str]:
    violations: List[str] = []
    for p in files:
        rel = p.relative_to(root)
        parts = rel.parts
        if len(parts) == 1:
            if parts[0] not in ALLOWED_ROOT_FILES:
                violations.append(f"[ALLOWLIST] Unexpected root file: {rel}")
        elif parts[0] not in ALLOWED_TOP_DIRS:
            violations.append(f"[ALLOWLIST] Disallowed top-level directory '{parts[0]}' in {rel}")
        if p.suffix.lower() not in ALLOWED_EXTS:
            violations.append(f"[ALLOWLIST] Disallowed extension '{p.suffix}' in {rel}")
        try:
            raw = p.read_bytes()
        except OSError as exc:
            violations.append(f"[IO] {rel}: {exc}")
            continue
        if base_audit.is_binary_bytes(raw) and len(raw) > base_audit.MAX_BINARY_BYTES:
            violations.append(f"[BINARY-SIZE] {rel}: {len(raw)} bytes > {base_audit.MAX_BINARY_BYTES}")
    return violations


def check_residuals(root: Path, files: Sequence[Path]) -> List[str]:
    """Scan for deprecated patterns using NUL-masking to strip exempt substrings first."""
    violations: List[str] = []
    for p in files:
        rel_str = p.relative_to(root).as_posix()
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if base_audit.is_binary_bytes(raw):
            continue
        text = raw.decode("utf-8", errors="replace")
        for rule in RESIDUAL_RULES:
            only_paths = rule.get("only_paths")
            if only_paths and rel_str not in only_paths:
                continue
            exempt_pats = rule.get("exempt") or []
            if any(ep.search(rel_str) for ep in exempt_pats):  # type: ignore[union-attr]
                continue
            pat: re.Pattern[str] = rule["pattern"]  # type: ignore[assignment]
            masks: Sequence[re.Pattern[str]] = rule.get("mask") or []  # type: ignore[assignment]
            for line_no, line in enumerate(text.splitlines(), start=1):
                masked = line
                for mp in masks:
                    masked = mp.sub(lambda m: "\x00" * len(m.group(0)), masked)
                if pat.search(masked):
                    violations.append(f"[{rule['id']}] {rel_str}:{line_no} {rule['message']}")
    return violations


def check_doc_links(root: Path) -> List[str]:
    violations: List[str] = []
    for name in DOC_FILES:
        doc_p = root / name
        if not doc_p.is_file():
            continue
        text = doc_p.read_text(encoding="utf-8", errors="replace")
        in_fence = False
        for line_no, line in enumerate(text.splitlines(), start=1):
            if line.strip().startswith("```"):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            for m in MD_LINK_RE.finditer(line):
                href = m.group(1).strip()
                if not href or href.startswith(("#", "http://", "https://", "mailto:", "data:")):
                    continue
                target_rel = href.split("#", 1)[0].split("?", 1)[0]
                if not target_rel:
                    continue
                resolved = (doc_p.parent / target_rel).resolve()
                if not resolved.exists():
                    violations.append(f"[BROKEN-LINK] {name}:{line_no} -> {href}")
    return violations


def run_optional_gitleaks(root: Path) -> Tuple[bool, List[str]]:
    gl = shutil.which("gitleaks")
    if not gl:
        return False, []
    try:
        res = subprocess.run(
            [gl, "dir", str(root), "--redact", "--no-banner"],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if res.returncode == 0:
            return True, []
        out = (res.stdout + "\n" + res.stderr).strip()
        if "unknown command" in out.lower():
            res2 = subprocess.run(
                [gl, "detect", "--source", str(root), "--no-git", "--redact"],
                capture_output=True,
                text=True,
                timeout=60,
            )
            if res2.returncode == 0:
                return True, []
            return True, [f"[GITLEAKS] {(res2.stdout + res2.stderr).strip()[:300]}"]
        return True, [f"[GITLEAKS] {out[:300]}"]
    except Exception as exc:
        return True, [f"[GITLEAKS-ERR] {exc}"]


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="OSS Release & Pre-Push Gate for agents-reports")
    parser.add_argument(
        "--blocklist-file",
        default=os.environ.get("AR_HYGIENE_BLOCKLIST", ""),
        help="Optional local path to extra regex rules (never committed)",
    )
    parser.add_argument(
        "--pre-push",
        action="store_true",
        help="Fail-closed pre-push mode: requires local private denylist to exist",
    )
    parser.add_argument(
        "--skip-gitleaks",
        action="store_true",
        help="Skip optional gitleaks invocation",
    )
    args = parser.parse_args(argv)

    blocklist_path = args.blocklist_file.strip()
    if args.pre_push:
        if not blocklist_path:
            blocklist_path = str(DEFAULT_DENYLIST)
        if not Path(blocklist_path).expanduser().is_file():
            print(
                f"OSS GATE FAIL-CLOSED (--pre-push): required private denylist missing at {blocklist_path}",
                file=sys.stderr,
            )
            return 2

    extra_rules = base_audit.load_extra_blocklist(blocklist_path) if blocklist_path else []
    rules = list(base_audit.FORBIDDEN_PATTERNS) + extra_rules

    tracked = _git_tracked_files(REPO_ROOT)
    violations: List[str] = []
    violations.extend(check_allowlist_and_sizes(REPO_ROOT, tracked))
    violations.extend(base_audit.scan_files(REPO_ROOT, rules))
    violations.extend(base_audit.scan_git_commits(REPO_ROOT, rules))
    violations.extend(check_residuals(REPO_ROOT, tracked))
    violations.extend(check_doc_links(REPO_ROOT))

    gl_ran = False
    if not args.skip_gitleaks:
        gl_ran, gl_v = run_optional_gitleaks(REPO_ROOT)
        violations.extend(gl_v)

    if violations:
        print(f"OSS GATE FAILED: {len(violations)} violation(s) detected:\n", file=sys.stderr)
        for v in violations:
            print(f"  - {v}", file=sys.stderr)
        return 1

    print(
        f"OSS GATE PASSED: {len(tracked)} tracked files checked, "
        f"extra_rules={len(extra_rules)}, gitleaks={'ran' if gl_ran else 'skipped'}, 0 violations."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
