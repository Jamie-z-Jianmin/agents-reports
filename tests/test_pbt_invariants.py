"""Property-Based Testing (Hypothesis) suite for Agents Reports core invariants (PR budget <= 12s)."""
from __future__ import annotations

import json
import re
import tempfile
from html.parser import HTMLParser
from pathlib import Path

import pytest

hypothesis = pytest.importorskip("hypothesis")
from hypothesis import given, settings, strategies as st  # noqa: E402
from hypothesis.stateful import Bundle, RuleBasedStateMachine, invariant, rule  # noqa: E402

from agents_reports import compiler  # noqa: E402

PR_SETTINGS = settings(max_examples=40, deadline=None)


class _ActiveTagChecker(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.bad: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "svg", "iframe", "object", "embed"):
            self.bad.append(f"tag:{t}")
        for k, v in attrs:
            kl = k.lower()
            vl = (v or "").strip().lower()
            if kl.startswith("on"):
                self.bad.append(f"attr:{kl}")
            if kl in ("href", "src", "action") and vl.startswith(("javascript:", "vbscript:", "data:text/html")):
                self.bad.append(f"uri:{kl}={vl[:24]}")


_XSS_SNIPPETS = st.sampled_from([
    "<script>alert(1)</script>",
    "<svg onload=alert(1)>",
    "<img src=x onerror=alert(1)>",
    "[click](javascript:alert(1))",
    '<details open ontoggle="alert(1)"><summary>x</summary></details>',
    "__AR_BAKED_STATE_DATA__",
    "__AR_ASSET_POOL_DATA__",
    "__AR_MD_CONFIG_DATA__",
    "</script><script>alert(1)</script>",
])
_TRAVERSAL_REFS = st.sampled_from([
    "../outside.txt",
    "../../etc/passwd",
    "%2e%2e/outside.svg",
    "/etc/hosts",
    "file:///etc/passwd",
])


@PR_SETTINGS
@given(
    title=st.one_of(st.text(alphabet="abcXYZ0123 _-<>\"'", min_size=1, max_size=30), _XSS_SNIPPETS),
    chunks=st.lists(
        st.one_of(
            st.text(alphabet="abcXYZ0123 \n_-`", min_size=1, max_size=40),
            _XSS_SNIPPETS,
            _TRAVERSAL_REFS.map(lambda r: f"![x]({r})"),
        ),
        min_size=1,
        max_size=6,
    ),
)
def test_pbt_markdown_xss_marker_and_confinement(title: str, chunks: list[str]) -> None:
    """Invariant: Arbitrary adversarial Markdown never crashes template markers, emits active HTML, or copies outside files."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        outside = base / "outside.txt"
        outside.write_text("SECRET_OUTSIDE", encoding="utf-8")
        ws = base / "ws"
        ws.mkdir()
        md = ws / "in.md"
        safe_title = json.dumps(title, ensure_ascii=False)
        md.write_text(
            f"---\nschema: agents-reports/report/v1\ntitle: {safe_title}\nstatus: reviewing\n"
            'tldr:\n  - "PBT test"\n---\n\n## Section 1 {#blk-1}\n\n' + "\n\n".join(chunks) + "\n",
            encoding="utf-8",
        )
        paths = compiler.get_paths(reports_dir=str(base / "reports"), cache_dir=str(base / "cache"))
        rc, res = compiler.cmd_publish(
            md_file=str(md), paths=paths, project="pbt", slug="xss", date_str="2027-01-02", no_ingest=True
        )
        assert rc == 0 and res["ok"] is True
        bdir = base / "reports" / "pbt" / "2027-01-02_xss"
        assert not (bdir / "v1" / "assets" / "outside.txt").exists()
        view_html = (bdir / "view.html").read_text(encoding="utf-8")
        m = re.search(r'<script type="application/json" id="ar-baked-state">([\s\S]*?)</script>', view_html)
        assert m is not None
        baked = json.loads(m.group(1))
        checker = _ActiveTagChecker()
        checker.feed(baked["versions"]["v1"]["body_html"])
        assert checker.bad == [], f"Active HTML survived: {checker.bad}"


@PR_SETTINGS
@given(
    patches=st.lists(
        st.fixed_dictionaries({
            "uid": st.text(alphabet="abcdef0123456789", min_size=4, max_size=10),
            "short_id": st.sampled_from(["#1", "#2", "#3", ""]),
            "version": st.one_of(st.integers(min_value=-2, max_value=5), st.just('1<img src=x onerror=1>')),
            "mark_id": st.text(alphabet="abcdef0123456789", min_size=4, max_size=8),
        }),
        min_size=1,
        max_size=10,
    )
)
def test_pbt_merge_comments_short_id_uniqueness_and_marks_monotonic(patches: list[dict]) -> None:
    """Invariant: Merging arbitrary concurrent patches guarantees unique short_ids, positive int versions, and non-destructive marks."""
    with tempfile.TemporaryDirectory() as td:
        cur = compiler.load_comments(Path(td), "pbt/2027-01-02_merge")
    seen_marks: set[str] = set()
    for i, item in enumerate(patches):
        seen_marks.add(item["mark_id"])
        patch = {
            "owner_seq": 2,
            "comments": [{
                "short_id": item["short_id"],
                "uid": f"u-{item['uid']}",
                "block_id": "blk-1",
                "version": item["version"],
                "assignee": "agent",
                "events": [{"event_uid": f"e-{i}", "ts": f"2027-01-02T00:00:{i:02d}Z", "state": "waiting", "actor": "r", "note": "n"}],
            }],
            "marks": [{"id": item["mark_id"], "block_id": "blk-1", "exact": "hello"}],
        }
        cur, _ = compiler.merge_comments_patch(cur, patch)

    sids = [c["short_id"] for c in cur["comments"]]
    assert len(sids) == len(set(sids)), f"Duplicate short_id detected: {sids}"
    for c in cur["comments"]:
        assert isinstance(c["version"], int) and c["version"] >= 1
    persisted_marks = {m["id"] for m in cur["marks"]}
    assert seen_marks.issubset(persisted_marks)


@PR_SETTINGS
@given(
    user=st.text(alphabet="abcdefghijklmnopqrstuvwxyz0123456789", min_size=4, max_size=10),
    secret_tail=st.text(alphabet="ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789", min_size=14, max_size=20),
    ip_last=st.integers(min_value=1, max_value=254),
)
def test_pbt_standalone_redact_zero_leak(user: str, secret_tail: str, ip_last: int) -> None:
    """Invariant: --standalone --redact leaks zero home paths, HTML comments, API tokens, or RFC1918 IPs."""
    with tempfile.TemporaryDirectory() as td:
        base = Path(td)
        paths = compiler.get_paths(reports_dir=str(base / "reports"), cache_dir=str(base / "cache"))
        md = base / "r.md"
        tok = "sk-" + f"proj-{secret_tail}"
        priv_ip = f"10.0.42.{ip_last}"
        comment_secret = f"HIDDEN_{secret_tail}"
        home_p = "/" + "Users" + f"/{user}"
        pct_p = "%2F" + "Users" + f"%2F{user}%2Fdoc"
        win_p = "C:\\" + "Users" + f"\\{user}\\x"
        md.write_text(
            "---\nschema: agents-reports/report/v1\ntitle: PBT Redact\nstatus: reviewing\n"
            f'tldr:\n  - "Path {home_p} and {pct_p}"\n---\n\n'
            f"<!-- {comment_secret} -->\n\n"
            f"## S1 {{#blk-1}}\n\nWindows {win_p} and token {tok} and ip {priv_ip}.\n",
            encoding="utf-8",
        )
        rc_p, res_p = compiler.cmd_publish(
            md_file=str(md), paths=paths, project=f"priv_{user}", slug="pbt-redact", date_str="2027-01-02", no_ingest=True
        )
        assert rc_p == 0
        out = base / "out.html"
        rc_e, _ = compiler.cmd_export_standalone(bundle_id=res_p["bundle_id"], paths=paths, out_path=str(out), redact=True)
        assert rc_e == 0
        html_doc = out.read_text(encoding="utf-8")
        for needle in (home_p, "%2F" + "Users" + f"%2F{user}", "Users" + f"\\{user}", comment_secret, tok, priv_ip, f"priv_{user}"):
            assert needle not in html_doc, f"Leaked {needle}"


class ReportConcurrencyMachine(RuleBasedStateMachine):
    """Stateful PBT over publish/seal/reopen and concurrent merge invariants."""

    tabs = Bundle("tabs")

    def __init__(self) -> None:
        super().__init__()
        self._td = tempfile.TemporaryDirectory()
        self.base = Path(self._td.name)
        self.paths = compiler.get_paths(reports_dir=str(self.base / "reports"), cache_dir=str(self.base / "cache"))
        md = self.base / "v1.md"
        md.write_text("---\nschema: agents-reports/report/v1\ntitle: SM\nstatus: reviewing\ntldr:\n  - \"v1\"\n---\n\n## S1\nBody.\n", encoding="utf-8")
        rc, res = compiler.cmd_publish(md_file=str(md), paths=self.paths, project="sm", slug="run", date_str="2027-01-02", no_ingest=True)
        assert rc == 0
        self.bid = res["bundle_id"]
        self.bdir = self.base / "reports" / self.bid
        self.step_n = 0

    def teardown(self) -> None:
        self._td.cleanup()

    @rule(target=tabs)
    def open_tab(self) -> dict:
        meta = json.loads((self.bdir / "meta.json").read_text(encoding="utf-8"))
        c = compiler.load_comments(self.bdir, self.bid)
        return {"base_v": int(meta["latest"]), "rev": int(c.get("rev") or 0), "status": meta["status"]}

    @rule()
    def agent_publish_or_seal(self) -> None:
        meta = json.loads((self.bdir / "meta.json").read_text(encoding="utf-8"))
        if meta["status"] == "reviewing":
            self.step_n += 1
            md = self.base / f"v{self.step_n}.md"
            md.write_text(f"---\nschema: agents-reports/report/v1\ntitle: SM\nstatus: reviewing\ntldr:\n  - \"v{self.step_n}\"\n---\n\n## S1\nBody {self.step_n}.\n", encoding="utf-8")
            compiler.cmd_publish(md_file=str(md), paths=self.paths, project="sm", slug="run", date_str="2027-01-02", no_ingest=True)

    @rule()
    def seal_bundle(self) -> None:
        meta_p = self.bdir / "meta.json"
        meta = json.loads(meta_p.read_text(encoding="utf-8"))
        meta["status"] = "sealed"
        compiler.atomic_write_json(meta_p, meta)

    @rule(tab=tabs)
    def tab_attempt_merge(self, tab: dict) -> None:
        meta = json.loads((self.bdir / "meta.json").read_text(encoding="utf-8"))
        c = compiler.load_comments(self.bdir, self.bid)
        # Model CAS check enforced by bridge._handle_report_submit
        if tab["base_v"] < int(meta["latest"]) or meta["status"] == "sealed" or tab["rev"] != int(c.get("rev") or 0):
            return
        self.step_n += 1
        patch = {
            "owner_seq": int(c.get("owner_seq") or 1) + 1,
            "comments": [{
                "short_id": "#1",
                "uid": f"u-sm-{self.step_n}",
                "block_id": "blk-1",
                "version": tab["base_v"],
                "assignee": "agent",
                "events": [{"event_uid": f"e-{self.step_n}", "ts": "2027-01-02T00:00:00Z", "state": "waiting", "actor": "r", "note": "ok"}],
            }],
            "marks": [{"id": f"mk-{self.step_n}", "block_id": "blk-1", "exact": "Body"}],
        }
        merged, _ = compiler.merge_comments_patch(c, patch)
        compiler.atomic_write_json(self.bdir / "comments.json", merged)

    @invariant()
    def inv_unique_short_ids_and_valid_rev(self) -> None:
        c = compiler.load_comments(self.bdir, self.bid)
        sids = [x["short_id"] for x in c.get("comments") or []]
        assert len(sids) == len(set(sids))
        assert int(c.get("rev") or 0) >= 0


TestReportConcurrencySM = ReportConcurrencyMachine.TestCase
TestReportConcurrencySM.settings = settings(max_examples=15, stateful_step_count=10, deadline=None)
