"""Stage 3 (v0.3.0) tests: fine-grained diff hunks, CLI DI & status --json, and trilingual i18n parity."""
from __future__ import annotations

import io
import json
from contextlib import redirect_stdout
from pathlib import Path

from agents_reports import cli, compiler, diff_engine, i18n
from agents_reports.hooks import DefaultBridgeHooks


def test_compute_fine_hunks_pinpoints_single_table_cell_and_word_edits() -> None:
    """Fine-grained hunks capture row-18 single-cell edits (>1200 chars in) with inline del/ins spans."""
    old_rows = "\n".join(
        f"| Gate-{i:02d} | CONDITIONAL GO | PASS | 42.8 ms | Row {i:02d} stable note |"
        for i in range(1, 25)
    )
    new_rows = old_rows.replace(
        "| Gate-18 | CONDITIONAL GO | PASS | 42.8 ms | Row 18 stable note |",
        "| Gate-18 | CONDITIONAL GO | PASS | 18.4 ms | Row 18 stable note |",
    )
    hunks = diff_engine.compute_fine_hunks(old_rows, new_rows)
    assert len(hunks) == 1
    assert hunks[0]["old_start"] >= 16
    del_rows = [r for r in hunks[0]["rows"] if r["kind"] == "del"]
    ins_rows = [r for r in hunks[0]["rows"] if r["kind"] == "ins"]
    assert len(del_rows) == 1 and len(ins_rows) == 1
    assert any(sp["op"] == "del" and "42" in sp["text"] for sp in del_rows[0]["spans"])
    assert any(sp["op"] == "ins" and "18" in sp["text"] for sp in ins_rows[0]["spans"])


def test_cli_di_hooks_and_status_json_subcommand(tmp_path: Path) -> None:
    """cli.main(hooks=..., paths_factory=...) propagates hooks and `status --json` reports structured counts."""
    reports_root = tmp_path / "reports"
    cache_dir = tmp_path / "cache"

    class CustomHooks(DefaultBridgeHooks):
        locale = "zh-Hant"
        meta_prefix = "custom"

    def _paths_factory(_args):
        return compiler.get_paths(reports_dir=str(reports_root), cache_dir=str(cache_dir))

    # Init + publish via cli.main DI
    buf_init = io.StringIO()
    with redirect_stdout(buf_init):
        rc_i = cli.main(["init", "projA", "ux-check", "--date", "2027-01-02"], hooks=CustomHooks(), paths_factory=_paths_factory)
    assert rc_i == 0
    md_path = Path(buf_init.getvalue().strip())
    assert md_path.is_file()

    buf_pub = io.StringIO()
    with redirect_stdout(buf_pub):
        rc_p = cli.main(["publish", str(md_path), "--no-ingest"], hooks=CustomHooks(), paths_factory=_paths_factory)
    assert rc_p == 0
    pub = json.loads(buf_pub.getvalue())
    assert pub["ok"] is True

    # Verify custom hook locale + meta_prefix propagated through cli.main DI
    view_html = (reports_root / pub["bundle_id"] / "view.html").read_text(encoding="utf-8")
    assert '"bridge_meta_prefix": "custom"' in view_html
    assert 'lang="zh-Hant"' in view_html

    # Query `status --json`
    buf_st = io.StringIO()
    with redirect_stdout(buf_st):
        rc_s = cli.main(["status", "--json", "--status", "reviewing"], hooks=CustomHooks(), paths_factory=_paths_factory)
    assert rc_s == 0
    st_obj = json.loads(buf_st.getvalue())
    assert st_obj["ok"] is True
    assert st_obj["counts"]["reviewing"] == 1
    assert len(st_obj["bundles"]) == 1
    assert st_obj["bundles"][0]["bundle_id"] == pub["bundle_id"]


def test_trilingual_i18n_key_parity() -> None:
    """All 3 locales (en / zh-Hant / zh-Hans) must expose the exact same set of non-empty UI keys."""
    bundles = i18n.get_all_bundles()
    en_keys = set(bundles["en"].keys())
    for loc in ("zh-Hant", "zh-Hans"):
        loc_keys = set(bundles[loc].keys())
        assert loc_keys == en_keys, f"i18n key mismatch in {loc}: missing={en_keys - loc_keys}, extra={loc_keys - en_keys}"
        assert all(str(v).strip() for v in bundles[loc].values())


def test_rail_decision_card_overflow_wrap_guard() -> None:
    """Regression (#4): right-rail decision options & titles must enforce min-width:0 + overflow-wrap:anywhere."""
    css_path = Path(compiler.__file__).resolve().parent / "assets" / "shared.css"
    css = css_path.read_text(encoding="utf-8")
    assert ".rail-card-head > span" in css
    assert ".rail-dec-opt > span:not(.rail-radio-dot)" in css
    opt_block = css.split(".rail-dec-opt {", 1)[1].split("}", 1)[0]
    assert "min-width: 0" in opt_block
    assert "overflow-wrap: anywhere" in opt_block
    span_block = css.split(".rail-dec-opt > span:not(.rail-radio-dot) {", 1)[1].split("}", 1)[0]
    assert "min-width: 0" in span_block
    assert "overflow-wrap: anywhere" in span_block
