"""Pluggable BridgeHooks Protocol and on-submit CLI hook dispatcher (strictly shell=False, JSON stdin)."""
from __future__ import annotations

import json
import os
import shlex
import subprocess
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Protocol, Tuple, runtime_checkable


@runtime_checkable
class BridgeHooks(Protocol):
    """Formal extension protocol for embedding Agents Reports into a host environment without monkey-patching."""

    token_header: str
    extra_token_headers: Tuple[str, ...]
    meta_prefix: str
    window_prefix: str
    accepted_patch_schemas: Tuple[str, ...]
    patch_globs: Tuple[str, ...]
    extra_blocked_segments: Tuple[str, ...]
    locale: str
    token_filename: str
    state_filename: str

    def inspect_cmd(self, bundle_id: str) -> str: ...

    def resolve_session(
        self,
        *,
        agent: str,
        session_id: str,
        session_title: str,
        workspace: str,
        bundle_id: str,
        default_title: str,
    ) -> Optional[Dict[str, Any]]: ...

    def deliver_review(
        self,
        event: Dict[str, Any],
        *,
        server: Any,
        meta: Dict[str, Any],
        comments_obj: Dict[str, Any],
        patch: Dict[str, Any],
        short_cmd: str,
        dispatch: bool,
    ) -> Optional[Dict[str, Any]]: ...

    def on_after_publish(self, result: Dict[str, Any], *, open_browser: bool) -> None: ...

    def health_extra(self, server: Any) -> Dict[str, Any]: ...

    def screencapture_bin(self) -> Optional[str]: ...

    def resolve_live_session_title(self, *, agent: str, session_id: str) -> Optional[str]: ...


class DefaultBridgeHooks:
    """Default OSS hooks implementation with standard AR headers and zero host coupling."""

    token_header: str = "X-AR-Token"
    extra_token_headers: Tuple[str, ...] = ()
    meta_prefix: str = "ar"
    window_prefix: str = "AR"
    accepted_patch_schemas: Tuple[str, ...] = ()
    patch_globs: Tuple[str, ...] = ()
    extra_blocked_segments: Tuple[str, ...] = ()
    locale: str = "en"
    token_filename: str = ".bridge_token"
    state_filename: str = "bridge.json"

    def inspect_cmd(self, bundle_id: str) -> str:
        return build_inspect_command(bundle_id)

    def resolve_session(
        self,
        *,
        agent: str,
        session_id: str,
        session_title: str,
        workspace: str,
        bundle_id: str,
        default_title: str,
    ) -> Optional[Dict[str, Any]]:
        return None

    def deliver_review(
        self,
        event: Dict[str, Any],
        *,
        server: Any,
        meta: Dict[str, Any],
        comments_obj: Dict[str, Any],
        patch: Dict[str, Any],
        short_cmd: str,
        dispatch: bool,
    ) -> Optional[Dict[str, Any]]:
        return None

    def on_after_publish(self, result: Dict[str, Any], *, open_browser: bool) -> None:
        return None

    def health_extra(self, server: Any) -> Dict[str, Any]:
        return {}

    def screencapture_bin(self) -> Optional[str]:
        return None

    def resolve_live_session_title(self, *, agent: str, session_id: str) -> Optional[str]:
        return None


def parse_hook_command(cmd: Optional[str]) -> Optional[List[str]]:
    """Parse a user-supplied hook command once at startup via shlex.split (never shell=True)."""
    if not cmd or not str(cmd).strip():
        return None
    argv = shlex.split(str(cmd).strip())
    if not argv or not argv[0].strip():
        raise ValueError("Invalid --on-submit command: empty executable")
    return argv


def build_inspect_command(bundle_id: str) -> str:
    """Recompute the canonical inspect CLI command strictly server-side from validated bundle_id."""
    return f"agents-reports inspect {bundle_id}"


def build_submit_event(
    *,
    bundle_id: str,
    version: int,
    status: str,
    comments_obj: Dict[str, Any],
    comments_path: Path,
    inspect_cmd: Optional[str] = None,
) -> Dict[str, Any]:
    """Construct a structured, sanitized JSON event payload for --on-submit hooks."""
    open_comments: List[Dict[str, Any]] = []
    attachments_count = 0
    for c in comments_obj.get("comments") or []:
        evs = c.get("events") or []
        last = evs[-1] if evs else {}
        if last.get("state") == "resolved":
            continue
        atts = c.get("attachments") or []
        if isinstance(atts, list):
            attachments_count += len(atts)
        open_comments.append({
            "short_id": str(c.get("short_id") or ""),
            "uid": str(c.get("uid") or ""),
            "block_id": str(c.get("block_id") or ""),
            "assignee": str(c.get("assignee") or ""),
            "note": str(evs[0].get("note") if evs else ""),
        })

    return {
        "event": "report.submitted",
        "bundle_id": bundle_id,
        "version": int(version),
        "status": str(status),
        "open_comments": open_comments,
        "decisions": dict(comments_obj.get("decisions") or {}),
        "attachments_count": attachments_count,
        "comments_path": str(comments_path.resolve()),
        "inspect_cmd": inspect_cmd or build_inspect_command(bundle_id),
    }


def _build_hook_env(event: Dict[str, Any]) -> Dict[str, str]:
    """Pass only allowlisted AR_* event vars on top of the host process environment."""
    env = os.environ.copy()
    env["AR_BUNDLE_ID"] = str(event["bundle_id"])
    env["AR_STATUS"] = str(event["status"])
    env["AR_COMMENTS_PATH"] = str(event["comments_path"])
    return env


class HookDispatcher:
    """Executes an argv hook strictly with shell=False and JSON delivered on stdin."""

    def __init__(self, cmd: Optional[str], *, timeout_sec: float = 60.0) -> None:
        self.argv = parse_hook_command(cmd)
        self.timeout_sec = timeout_sec

    @property
    def enabled(self) -> bool:
        return bool(self.argv)

    def dispatch_sync(self, event: Dict[str, Any], *, cwd: Optional[Path] = None) -> Dict[str, Any]:
        """Run the hook synchronously and return status metadata (useful for CLI & tests)."""
        if not self.argv:
            return {
                "dispatched": False,
                "route": "saved_only",
                "reason": "No --on-submit hook configured",
                "inspect_cmd": event["inspect_cmd"],
            }
        payload = json.dumps(event, ensure_ascii=False) + "\n"
        env = _build_hook_env(event)
        try:
            res = subprocess.run(
                self.argv,
                input=payload,
                text=True,
                capture_output=True,
                shell=False,
                env=env,
                cwd=str(cwd) if cwd else None,
                timeout=self.timeout_sec,
            )
            ok = res.returncode == 0
            return {
                "dispatched": ok,
                "route": "on_submit_hook",
                "returncode": res.returncode,
                "stdout": (res.stdout or "")[:500],
                "stderr": (res.stderr or "")[:500],
                "inspect_cmd": event["inspect_cmd"],
            }
        except Exception as exc:
            return {
                "dispatched": False,
                "route": "on_submit_hook_failed",
                "reason": str(exc)[:240],
                "inspect_cmd": event["inspect_cmd"],
            }

    def dispatch_async(
        self,
        event: Dict[str, Any],
        *,
        jobs_store: Dict[str, Dict[str, Any]],
        jobs_lock: threading.Lock,
        cwd: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """Spawn the configured hook in a background thread so HTTP responses return immediately."""
        if not self.argv:
            return {
                "dispatched": False,
                "route": "saved_only",
                "reason": "Saved directly to comments.json (no --on-submit hook configured).",
                "inspect_cmd": event["inspect_cmd"],
            }
        bundle_id = str(event["bundle_id"])
        job: Dict[str, Any] = {
            "state": "running",
            "route": "on_submit_hook",
            "target": Path(self.argv[0]).name,
            "base_latest": int(event["version"]),
            "ts": time.time(),
        }
        with jobs_lock:
            jobs_store[bundle_id] = dict(job)

        def _worker() -> None:
            res = self.dispatch_sync(event, cwd=cwd)
            final = {
                **job,
                "state": "done" if res.get("dispatched") else "failed",
                "returncode": res.get("returncode"),
                "error": res.get("stderr") or res.get("reason") or "",
                "finished_at": time.time(),
            }
            with jobs_lock:
                jobs_store[bundle_id] = final

        threading.Thread(target=_worker, daemon=True).start()
        return {
            "dispatched": True,
            "route": "on_submit_hook",
            "target": job["target"],
            "inspect_cmd": event["inspect_cmd"],
            "job": job,
        }
