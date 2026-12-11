"""qmd recall + reindex adapter.

Bridges the engine to the ``qmd`` CLI:

* **hot** recall  — ``qmd query --json`` (typed vector + rerank),
* **cold** recall — ``qmd search --json --index <cold>`` (BM25/FTS),
* **reindex**     — ``update`` -> ``embed -c <hot>`` -> ``status``.

Both tiers run on every recall: hot is primary, cold is ALWAYS surfaced as a
secondary section so not-yet-embedded material stays reachable. The reranker
floor only *flags* weak hot hits; it never gates cold.

Everything host-specific (binary path, working dir, WSL wrapping, collection
names) comes from :class:`~context_engine.models.QmdConfig`. The ``runner`` seam
(``argv -> combined stdout+stderr``) is injectable, so unit tests never require
qmd to be installed.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import signal
import subprocess
from typing import Any, Callable, Optional

from ..models import QmdConfig

Runner = Callable[[list[str]], str]

# Text-mode regexes (mock fixtures and legacy text output).
_SCORE_RE = re.compile(r"score:\s*([0-9]*\.?[0-9]+)", re.IGNORECASE)
_PATH_RE = re.compile(r"(?:result:|^)\s*(\S+\.md)")
_MISS_RE = re.compile(r"no results", re.IGNORECASE)


class QmdError(subprocess.SubprocessError):
    """Structured failure from an external recall CLI invocation."""

    def __init__(
        self,
        message: str,
        *,
        returncode: Optional[int] = None,
        stderr: str = "",
        stdout: str = "",
        timed_out: bool = False,
        timeout_seconds: Optional[float] = None,
    ) -> None:
        super().__init__(message)
        self.returncode = returncode
        self.stderr = stderr
        self.stdout = stdout
        self.timed_out = timed_out
        self.timeout_seconds = timeout_seconds

    def to_dict(self) -> dict[str, Any]:
        return {
            "error": str(self),
            "code": "timeout" if self.timed_out else "nonzero_exit",
            "timed_out": self.timed_out,
            "timeout_seconds": self.timeout_seconds,
            "returncode": self.returncode,
            "stderr": self.stderr[:500],
        }


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _extract_json_list(text: str) -> list[Any] | None:
    """Parse a JSON array from stdout, tolerating leading/trailing non-JSON lines."""
    stripped = text.strip()
    if stripped.startswith("["):
        try:
            data = json.loads(stripped)
            if isinstance(data, list):
                return data
        except (json.JSONDecodeError, ValueError):
            pass
    decoder = json.JSONDecoder()
    pos = 0
    while True:
        idx = text.find("[", pos)
        if idx == -1:
            return None
        try:
            obj, _end = decoder.raw_decode(text, idx)
            if isinstance(obj, list):
                return obj
        except (json.JSONDecodeError, ValueError):
            pass
        pos = idx + 1


def _try_parse_json(text: str) -> list[dict] | None:
    """Parse qmd ``--json`` stdout output into sorted ``[{path, score}]``."""
    data = _extract_json_list(text)
    if data is None:
        return None
    results = []
    for item in data:
        if not isinstance(item, dict):
            continue
        score = item.get("score")
        path = item.get("file", "")
        if score is None:
            continue
        try:
            score = float(score)
        except (TypeError, ValueError):
            continue
        results.append({"path": path, "score": score})
    results.sort(key=lambda r: r["score"], reverse=True)
    return results
def parse_results(text: str) -> list[dict]:
    """Parse qmd output into ``[{path, score}]`` sorted descending.

    Handles JSON (``--json``) and text (mock/legacy) shapes; ``[]`` on miss/empty.
    """
    if not text.strip():
        return []
    json_results = _try_parse_json(text)
    if json_results is not None:
        return json_results
    if _MISS_RE.search(text):
        return []
    results: list[dict] = []
    for line in text.splitlines():
        sm = _SCORE_RE.search(line)
        pm = _PATH_RE.search(line)
        if sm and pm:
            results.append({"path": pm.group(1), "score": float(sm.group(1))})
    results.sort(key=lambda r: r["score"], reverse=True)
    return results


def should_fallback(hot_output: str, rerank_floor: float = 0.30) -> bool:
    """True if hot results are absent or the top score is below ``rerank_floor``.

    A pure flagging helper (metadata only); it does NOT gate cold recall.
    """
    results = parse_results(hot_output)
    if not results:
        return True
    return results[0]["score"] < rerank_floor


def _normalize_path(path: str) -> str:
    """Strip a ``?index=...`` query suffix so cold paths compare to hot paths."""
    if "?" in path:
        path = path[: path.index("?")]
    return path


def _dedup_cold(hot_results: list[dict], cold_results: list[dict]) -> list[dict]:
    """Return cold results with any path matching a hot path removed."""
    hot_paths = {_normalize_path(r["path"]) for r in hot_results}
    return [r for r in cold_results if _normalize_path(r["path"]) not in hot_paths]


# ---------------------------------------------------------------------------
# Command construction
# ---------------------------------------------------------------------------

def hot_command(query: str, qmd: QmdConfig) -> list[str]:
    """argv for a hot (vector/rerank) recall with explicit ``--`` terminator.

    The query is a RAW argv element — no surrounding quotes. An explicit ``--``
    option terminator precedes the query so leading-dash queries cannot be
    parsed as CLI options (``REQ-RET-07B``).
    """
    return [qmd.hot_verb, qmd.json_flag, "--", query]


def cold_command(query: str, qmd: QmdConfig) -> list[str]:
    """argv for a cold (BM25/FTS) recall with explicit ``--`` terminator.

    Uses ``search`` (NOT ``query``) on the cold index — ``query --index cold``
    would trigger a large reranker-model download.
    """
    return [qmd.cold_verb, qmd.json_flag, "--index", qmd.cold_index, "--", query]


def reindex_commands(qmd: QmdConfig) -> tuple[list[list[str]], list[str]]:
    """Return ``(commands, labels)`` for an incremental reindex.

    ``update`` re-scans markdown, ``embed -c <hot>`` refreshes the hot vector
    collection (the only embedded one), ``status`` reports health.
    """
    commands = [["update"], ["embed", "-c", qmd.hot_collection], ["status"]]
    labels = ["update", "embed", "status"]
    return commands, labels


# ---------------------------------------------------------------------------
# Default runner (shell out to qmd)
# ---------------------------------------------------------------------------

def _quote_shell_path(path: str) -> str:
    """Shell-quote a path while allowing a leading ``~`` / ``~/`` to expand in bash."""
    if path == "~":
        return '"$HOME"'
    if path.startswith("~/"):
        rest = path[2:]
        return '"$HOME"/' + shlex.quote(rest) if rest else '"$HOME"/'
    return shlex.quote(path)


def build_shell_command(qmd: QmdConfig, args: list[str]) -> str:
    """Build a POSIX-shell command string for the ``bash -lc`` runner paths.

    Leading ``~`` / ``~/`` in ``qmd.cwd`` and ``qmd.bin`` expands via ``"$HOME"``
    while every remaining path segment and argument (including the raw query)
    is shell-quoted via :func:`shlex.quote`.
    """
    bin_part = _quote_shell_path(qmd.bin)
    cwd_part = _quote_shell_path(qmd.cwd)
    arg_parts = " ".join(shlex.quote(a) for a in args)
    cmd = f"{bin_part} {arg_parts}" if arg_parts else bin_part
    return f"cd {cwd_part} && {cmd}"


def make_runner(qmd: QmdConfig) -> Runner:
    """Build the default subprocess runner from config.

    * Honors ``wsl_wrap`` (Windows host -> WSL) and ``login_shell`` (``bash -lc``
      with safe ``~`` expansion).
    * Enforces ``qmd.timeout_seconds`` (``REQ-PRF-04``), raising :class:`QmdError`
      with ``timed_out=True`` on expiration.
    * Inspects ``proc.returncode`` on every call (``REQ-RET-07``), raising
      :class:`QmdError` on any non-zero exit.
    * Returns ``proc.stdout`` strictly separated from ``proc.stderr``
      (``REQ-RET-07A``).
    """
    timeout = qmd.timeout_seconds

    def runner(args: list[str]) -> str:
        if qmd.wsl_wrap or qmd.login_shell:
            cmd = build_shell_command(qmd, args)
            argv = (["wsl", "bash", "-lc", cmd] if qmd.wsl_wrap
                    else ["bash", "-lc", cmd])
            run_cwd = None
        else:
            argv = [qmd.bin, *args]
            run_cwd = qmd.cwd
        popen_kwargs: dict[str, Any] = {}
        if os.name != "nt":
            popen_kwargs["start_new_session"] = True
        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=run_cwd,
            **popen_kwargs,
        )
        try:
            stdout, stderr = proc.communicate(timeout=timeout)
        except subprocess.TimeoutExpired as exc:
            if os.name == "nt":
                try:
                    subprocess.run(
                        ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                        capture_output=True,
                        timeout=5,
                    )
                except (OSError, subprocess.SubprocessError):
                    pass
            else:
                try:
                    os.killpg(proc.pid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass
            for stream in (proc.stdout, proc.stderr):
                if stream is not None:
                    try:
                        stream.close()
                    except OSError:
                        pass
            out_s = (
                exc.stdout.decode("utf-8", errors="replace")
                if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            )
            err_s = (
                exc.stderr.decode("utf-8", errors="replace")
                if isinstance(exc.stderr, bytes) else (exc.stderr or "")
            )
            raise QmdError(
                f"qmd timed out after {timeout}s",
                returncode=None,
                stderr=err_s,
                stdout=out_s,
                timed_out=True,
                timeout_seconds=timeout,
            ) from exc
        stdout = stdout or ""
        stderr = stderr or ""
        if proc.returncode != 0:
            detail = stderr.strip() or stdout.strip() or f"exit status {proc.returncode}"
            first_line = detail.splitlines()[0][:200]
            raise QmdError(
                f"qmd exited with status {proc.returncode}: {first_line}",
                returncode=proc.returncode,
                stderr=stderr,
                stdout=stdout,
                timed_out=False,
            )
        return stdout
    return runner


def _error_payload(exc: Exception, *, tier: str | None = None) -> dict[str, Any]:
    if isinstance(exc, QmdError):
        payload = exc.to_dict()
    elif isinstance(exc, subprocess.TimeoutExpired):
        payload = {
            "error": f"qmd timed out after {exc.timeout}s",
            "code": "timeout",
            "timed_out": True,
            "timeout_seconds": exc.timeout,
            "returncode": None,
            "stderr": "",
        }
    else:
        payload = {
            "error": f"{type(exc).__name__}: {exc}",
            "code": "os_error",
            "timed_out": False,
            "timeout_seconds": None,
            "returncode": None,
            "stderr": "",
        }
    if tier is not None:
        payload["tier"] = tier
    return payload


# ---------------------------------------------------------------------------
# Public recall / reindex / probe
# ---------------------------------------------------------------------------

def recall(query: str, *, qmd: Optional[QmdConfig] = None,
           runner: Optional[Runner] = None,
           include_cold: bool = True) -> dict:
    """Run hot query and (when ``include_cold`` is True) cold search.

    Return shape::

        {"ok": bool, "hot": [...], "cold": [...], "tiers": [...],
         "weak_hot": bool, "error": dict | None, "errors": [...]}

    Non-zero exits, timeouts, and OS errors are caught and returned as
    structured failure records rather than silently treated as empty hits.
    """
    qmd = qmd or QmdConfig()
    runner = runner or make_runner(qmd)
    errors: list[dict[str, Any]] = []

    hot_raw = ""
    hot_failed = False
    try:
        hot_raw = runner(hot_command(query, qmd))
        hot_results = parse_results(hot_raw)
    except (QmdError, OSError, subprocess.SubprocessError) as exc:
        hot_results = []
        hot_failed = True
        errors.append(_error_payload(exc, tier="hot"))

    unique_cold: list[dict] = []
    if include_cold and not hot_failed:
        try:
            cold_raw = runner(cold_command(query, qmd))
            cold_results = parse_results(cold_raw)
            unique_cold = _dedup_cold(hot_results, cold_results)[: qmd.cold_cap]
        except (QmdError, OSError, subprocess.SubprocessError) as exc:
            unique_cold = []
            errors.append(_error_payload(exc, tier="cold"))

    tiers: list[str] = []
    if hot_results:
        tiers.append("hot")
    if unique_cold:
        tiers.append("cold")

    first_error = errors[0] if errors else None
    return {
        "ok": not errors,
        "hot": hot_results,
        "cold": unique_cold,
        "tiers": tiers,
        "weak_hot": True if hot_failed else should_fallback(hot_raw, qmd.rerank_floor),
        "error": first_error,
        "errors": errors,
        "timed_out": any(bool(e.get("timed_out")) for e in errors),
    }


def reindex(*, qmd: Optional[QmdConfig] = None, runner: Optional[Runner] = None,
            apply: bool = True) -> dict:
    """Run the incremental reindex via the generic executor.

    Dry-run (``apply=False``) returns the planned commands without calling qmd.
    Subprocess failures and timeouts return a structured failure dict with
    ``ok=False`` and ``error`` populated.
    """
    from ..core import reindex as _reindex  # local import avoids core<->adapter cycle

    qmd = qmd or QmdConfig()
    commands, labels = reindex_commands(qmd)
    run = runner or make_runner(qmd)
    try:
        return _reindex.run(commands, runner=run, apply=apply, labels=labels)
    except (QmdError, OSError, subprocess.SubprocessError) as exc:
        payload = _error_payload(exc)
        return {"ok": False, **payload}


def probe(*, qmd: Optional[QmdConfig] = None,
          runner: Optional[Runner] = None) -> dict:
    """Best-effort availability check for ``doctor``.

    Returns ``{"available": bool, "detail": str, ...}``. Never raises — a
    missing backend, timeout, missing WSL, or non-zero exit all resolve to
    ``available=False``.
    """
    qmd = qmd or QmdConfig()
    run = runner or make_runner(qmd)
    try:
        out = run(["--version"])
    except (QmdError, OSError, subprocess.SubprocessError) as exc:
        payload = _error_payload(exc)
        return {
            "available": False,
            "detail": payload["error"],
            "error": payload,
            "timed_out": payload["timed_out"],
            "returncode": payload["returncode"],
        }
    out = (out or "").strip()
    if not out:
        return {"available": False, "detail": "no output from `qmd --version`"}
    low = out.lower()
    if "not found" in low or "no such" in low or "command not found" in low:
        return {"available": False, "detail": out.splitlines()[0][:200]}
    return {"available": True, "detail": out.splitlines()[0][:200]}
