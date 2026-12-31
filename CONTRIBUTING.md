# Contributing to Agents Reports

Thanks for your interest in contributing to `agents-reports`!

## Local Setup

```bash
git clone https://github.com/Jamie-z-Jianmin/agents-reports.git
cd agents-reports
uv run --with-editable '.[dev]' pytest -v
```

## Quality & Security Gates

Before opening a pull request, make sure both gates pass locally:

1. **Test suite**:
   ```bash
   uv run --with-editable '.[dev]' pytest -v
   ```
2. **OSS hygiene & release gates**:
   ```bash
   python3 scripts/audit_oss_hygiene.py
   python3 scripts/oss_gate.py --skip-gitleaks
   ```

## Design & Coding Conventions

- Follow the locked visual tokens and reading typography rules in [DESIGN.md](DESIGN.md).
- Keep all UI strings, comments, and docs brand-neutral and portable across macOS and Linux.
- Never introduce `shell=True` subprocess calls, broaden the default `--allow-dir` scope, or weaken `nh3` sanitization or loopback bridge headers.
- Add regression tests in `tests/` for every bug fix or security boundary change.
