"""Local stdio-only Model Context Protocol (MCP) server.

Implements:
* ``REQ-IF-04``: Exposes four read-only tools (``compile_pack``, ``recall``,
  ``resolve_provenance``, ``audit_hot``) annotated ``readOnlyHint=True`` that
  perform zero writes to any Corpus path, Provenance Ledger, or Derived Index.
* ``REQ-IF-05``: Gates the two cold-only advisory write tools (``ingest_finding``
  and ``record_feedback``) behind BOTH a configured ``config.ingest_root`` AND
  ``allow_cold_ingest=True`` (CLI ``--allow-cold-ingest``), omitting both tools
  from ``tools/list`` and rejecting direct invocations whenever either condition
  is absent.
* ``REQ-IF-05A``: Confines accepted opt-in ``ingest_finding`` and
  ``record_feedback`` writes strictly beneath ``config.ingest_root``
  (``advisory=True``, ``is_truth_source=False``) and appends exactly one
  Provenance Ledger row per accepted record, leaving Hot Tier untouched.
* ``REQ-SEC-05``: Communicates exclusively over process ``stdin`` and ``stdout``
  using Python stdlib JSON-RPC 2.0 — imports zero network/socket modules and
  binds zero TCP or UDP sockets.
"""
from __future__ import annotations

import json
import sqlite3
import sys
from typing import Any, Optional, TextIO

from . import __version__
from .adapters.base import get_recall_adapter
from .adapters.qmd import QmdError
from .audit import hot_surface
from .config import ConfigError, resolve_manifest_path
from .core import feedback as feedback_mod
from .core import findings as findings_mod
from .core import provenance as provenance_mod
from .models import EngineConfig, PackRequest, validate_admissibility
from .packs.compiler import (
    _attach_citations_and_staleness,
    _hydrate_and_filter_live,
    _scan_hot_citations,
    compile_pack_data,
)

MCP_PROTOCOL_VERSION = "2024-11-05"

_READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "readOnlyHint": True,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_COLD_WRITE_ANNOTATIONS_IDEMPOTENT: dict[str, bool] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": True,
    "openWorldHint": False,
}

_COLD_WRITE_ANNOTATIONS_APPEND: dict[str, bool] = {
    "readOnlyHint": False,
    "destructiveHint": False,
    "idempotentHint": False,
    "openWorldHint": False,
}


def _read_only_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "compile_pack",
            "description": (
                "Compile a role-scoped governed Context Pack (read-only; "
                "enforces admissibility and citation staleness)."
            ),
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string"},
                    "role": {
                        "type": "string",
                        "enum": [
                            "orchestration",
                            "execution",
                            "verification",
                            "research",
                            "synthesis",
                            "handoff",
                        ],
                    },
                    "task": {"type": "string"},
                    "objective": {"type": "string"},
                    "max_hot": {"type": "integer", "minimum": 0},
                    "max_cold": {"type": "integer", "minimum": 0},
                    "max_admissibility": {
                        "type": "string",
                        "enum": ["public", "internal", "private", "proprietary"],
                    },
                    "prefer_domains": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["project", "role", "task"],
            },
        },
        {
            "name": "recall",
            "description": (
                "Run admissibility-filtered tiered recall over the configured "
                "Hot and Cold surfaces (read-only)."
            ),
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string"},
                    "include_cold": {"type": "boolean", "default": True},
                    "max_admissibility": {
                        "type": "string",
                        "enum": ["public", "internal", "private", "proprietary"],
                        "default": "internal",
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "resolve_provenance",
            "description": (
                "Resolve a 64-character SHA-256 digest against the read-only "
                "Provenance Derived Index."
            ),
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "sha256": {"type": "string"},
                },
                "required": ["sha256"],
            },
        },
        {
            "name": "audit_hot",
            "description": (
                "Run read-only governance audit over the configured Hot Tier surface."
            ),
            "annotations": dict(_READ_ONLY_ANNOTATIONS),
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
        },
    ]


def _cold_ingest_tools() -> list[dict[str, Any]]:
    return [
        {
            "name": "ingest_finding",
            "description": (
                "Ingest an advisory research Finding (context-engine/finding@1) "
                "into cold ingest_root with mandatory citations and explicit admissibility."
            ),
            "annotations": dict(_COLD_WRITE_ANNOTATIONS_IDEMPOTENT),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "investigation_id": {"type": "string"},
                    "lede": {"type": "string"},
                    "detail": {"type": "string"},
                    "title": {"type": "string"},
                    "finding_id": {"type": "string"},
                    "admissibility": {
                        "type": "string",
                        "enum": ["public", "internal", "private", "proprietary"],
                    },
                    "citations": {"type": "array", "items": {"type": "object"}},
                    "supersedes": {"type": "string"},
                    "tags": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["investigation_id", "lede", "admissibility", "citations"],
            },
        },
        {
            "name": "record_feedback",
            "description": (
                "Append an advisory Cold Tier Feedback Record (useful or not_useful) "
                "under ingest_root without modifying Hot Tier or recall rankings."
            ),
            "annotations": dict(_COLD_WRITE_ANNOTATIONS_APPEND),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "rating": {"type": "string", "enum": ["useful", "not_useful"]},
                    "note": {"type": "string"},
                    "target_sha256": {"type": "string"},
                    "task": {"type": "string"},
                    "role": {"type": "string"},
                    "recorded_by": {"type": "string"},
                },
                "required": ["target", "rating"],
            },
        },
    ]


class McpServer:
    """In-process JSON-RPC 2.0 dispatcher for the stdio MCP server."""

    def __init__(
        self,
        config: EngineConfig,
        *,
        allow_cold_ingest: bool = False,
        recall_runner: Any = None,
    ) -> None:
        self._config = config
        self._allow_cold_ingest = bool(allow_cold_ingest)
        self._recall_runner = recall_runner

    @property
    def cold_ingest_enabled(self) -> bool:
        """True iff BOTH --allow-cold-ingest and config.ingest_root are present (REQ-IF-05)."""
        return self._allow_cold_ingest and bool(
            self._config.ingest_root and str(self._config.ingest_root).strip()
        )

    def list_tools(self) -> list[dict[str, Any]]:
        tools = _read_only_tools()
        if self.cold_ingest_enabled:
            tools.extend(_cold_ingest_tools())
        return tools

    def handle_request(self, req: dict[str, Any]) -> Optional[dict[str, Any]]:
        """Process one decoded JSON-RPC 2.0 request dict; return response dict or None."""
        if not isinstance(req, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request: expected JSON object")

        req_id = req.get("id")
        method = req.get("method")
        raw_params = req.get("params")
        params: Any = {} if raw_params is None else raw_params
        is_notification = "id" not in req

        if not isinstance(method, str) or not method:
            if is_notification:
                return None
            return _jsonrpc_error(req_id, -32600, "Invalid Request: missing method")

        if method == "notifications/initialized" or (
            is_notification and method.startswith("notifications/")
        ):
            return None

        if method == "initialize":
            return _jsonrpc_result(
                req_id,
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": "context-engine",
                        "version": __version__,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_result(req_id, {})

        if method == "tools/list":
            return _jsonrpc_result(req_id, {"tools": self.list_tools()})

        if method == "tools/call":
            if not isinstance(params, dict):
                return _jsonrpc_error(req_id, -32602, "Invalid params: expected object")
            tool_name = params.get("name")
            raw_args = params.get("arguments")
            arguments: Any = {} if raw_args is None else raw_args
            if not isinstance(tool_name, str) or not isinstance(arguments, dict):
                return _jsonrpc_error(
                    req_id, -32602, "Invalid params: name (str) and arguments (object) required"
                )
            return self._dispatch_tool(req_id, tool_name, arguments)

        if is_notification:
            return None
        return _jsonrpc_error(req_id, -32601, f"Method not found: {method}")

    def _dispatch_tool(
        self, req_id: Any, tool_name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        allowed_names = {t["name"] for t in self.list_tools()}
        if tool_name not in allowed_names:
            return _jsonrpc_error(
                req_id,
                -32601,
                f"Tool not available: {tool_name!r}",
            )

        try:
            if tool_name == "compile_pack":
                payload = self._tool_compile_pack(arguments)
            elif tool_name == "recall":
                payload = self._tool_recall(arguments)
            elif tool_name == "resolve_provenance":
                payload = self._tool_resolve_provenance(arguments)
            elif tool_name == "audit_hot":
                payload = self._tool_audit_hot()
            elif tool_name == "ingest_finding":
                payload = self._tool_ingest_finding(arguments)
            elif tool_name == "record_feedback":
                payload = self._tool_record_feedback(arguments)
            else:  # pragma: no cover
                return _jsonrpc_error(req_id, -32601, f"Unknown tool: {tool_name!r}")
        except (
            ConfigError,
            findings_mod.FindingError,
            feedback_mod.FeedbackError,
            QmdError,
            ValueError,
            TypeError,
            RuntimeError,
            OSError,
            sqlite3.Error,
        ) as exc:
            return _jsonrpc_result(
                req_id,
                {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "structuredContent": {"error": str(exc)},
                    "isError": True,
                },
            )

        is_error = tool_name == "recall" and not bool(payload.get("ok", True))
        return _jsonrpc_result(
            req_id,
            {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(payload, ensure_ascii=False, sort_keys=True),
                    }
                ],
                "structuredContent": payload,
                "isError": is_error,
            },
        )
    # ------------------------------------------------------------------ #
    # Read-only tools (REQ-IF-04)
    # ------------------------------------------------------------------ #

    def _tool_compile_pack(self, args: dict[str, Any]) -> dict[str, Any]:
        project = str(args.get("project") or "").strip()
        role = str(args.get("role") or "").strip()
        task = str(args.get("task") or "").strip()
        if not project or not role or not task:
            raise ValueError("compile_pack requires non-empty project, role, and task")
        max_adm = validate_admissibility(args.get("max_admissibility") or "internal")
        raw_pref = args.get("prefer_domains") or []
        if not isinstance(raw_pref, list):
            raise ValueError("prefer_domains must be a list of strings")
        max_hot = _parse_nonneg_int(args, "max_hot", 8)
        max_cold = _parse_nonneg_int(args, "max_cold", 3)
        req = PackRequest(
            project=project,
            role=role,
            task=task,
            objective=str(args.get("objective") or ""),
            max_hot=max_hot,
            max_cold=max_cold,
            max_admissibility=max_adm,
            prefer_domains=[str(d) for d in raw_pref],
        )
        return compile_pack_data(
            req, config=self._config, recall_runner=self._recall_runner
        )

    def _tool_recall(self, args: dict[str, Any]) -> dict[str, Any]:
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("recall requires a non-empty query")
        include_cold = bool(args.get("include_cold", True))
        max_adm = validate_admissibility(args.get("max_admissibility") or "internal")

        adapter = get_recall_adapter(self._config, runner=self._recall_runner)
        raw = adapter.recall(query, include_cold=include_cold)
        roots = adapter.collection_roots()

        hot_hits, hot_excluded = _hydrate_and_filter_live(
            list(raw.get("hot", [])),
            tier="hot",
            max_admissibility=max_adm,
            collection_roots=roots,
        )
        hot_hits = _attach_citations_and_staleness(
            hot_hits, max_age_days=self._config.citation_max_age_days, now=None
        )
        if include_cold and raw.get("cold"):
            hot_citations = _scan_hot_citations(self._config.hot_root)
            cold_hits, cold_excluded = _hydrate_and_filter_live(
                list(raw.get("cold", [])),
                tier="cold",
                max_admissibility=max_adm,
                collection_roots=roots,
                hot_citations=hot_citations,
            )
            cold_hits = _attach_citations_and_staleness(
                cold_hits, max_age_days=self._config.citation_max_age_days, now=None
            )
        else:
            cold_hits, cold_excluded = [], 0

        tiers: list[str] = []
        if hot_hits:
            tiers.append("hot")
        if cold_hits:
            tiers.append("cold")

        return {
            "ok": bool(raw.get("ok", True)),
            "hot": hot_hits,
            "cold": cold_hits,
            "tiers": tiers,
            "excluded_counts": {"hot": hot_excluded, "cold": cold_excluded},
            "weak_hot": bool(raw.get("weak_hot", False)),
            "error": raw.get("error"),
        }

    def _tool_resolve_provenance(self, args: dict[str, Any]) -> dict[str, Any]:
        sha = str(args.get("sha256") or "").strip()
        if not sha:
            raise ValueError("resolve_provenance requires a non-empty sha256")
        if not self._config.index_db:
            raise ConfigError("index_db is not configured")
        return provenance_mod.resolve(self._config.index_db, sha)

    def _tool_audit_hot(self) -> dict[str, Any]:
        if not self._config.hot_root:
            raise ConfigError("hot_root is not configured")
        return hot_surface.audit_hot(
            self._config.hot_root,
            domain_map=self._config.domain_map,
            oversize_bytes=self._config.oversize_bytes,
            near_dup_threshold=self._config.near_dup_threshold,
            max_est_tokens=self._config.chunk_max_est_tokens,
            max_chars=self._config.chunk_max_chars,
            export_prefixes=self._config.export_prefixes,
            generic_stems=self._config.generic_stems,
            strip_prefixes=self._config.near_dup_strip_prefixes,
        )

    # ------------------------------------------------------------------ #
    # Opt-in cold-only advisory write tools (REQ-IF-05 / REQ-IF-05A)
    # ------------------------------------------------------------------ #

    def _tool_ingest_finding(self, args: dict[str, Any]) -> dict[str, Any]:
        assert self._config.ingest_root is not None
        manifest_path = resolve_manifest_path(self._config, "mcp_ingest")
        receipt = findings_mod.ingest_finding(
            args,
            cold_root=self._config.ingest_root,
            manifest_path=manifest_path,
            hot_root=self._config.hot_root,
            lede_max_chars=self._config.finding_lede_max_chars,
            detail_max_chars=self._config.finding_detail_max_chars,
            path_style=self._config.path_style,
        )
        return receipt.to_dict()

    def _tool_record_feedback(self, args: dict[str, Any]) -> dict[str, Any]:
        assert self._config.ingest_root is not None
        manifest_path = resolve_manifest_path(self._config, "mcp_feedback")
        receipt = feedback_mod.record_feedback(
            target=str(args.get("target") or ""),
            rating=str(args.get("rating") or ""),
            cold_root=self._config.ingest_root,
            manifest_path=manifest_path,
            note=str(args.get("note") or ""),
            target_sha256=(
                str(args["target_sha256"]) if args.get("target_sha256") is not None else None
            ),
            task=str(args.get("task") or ""),
            role=str(args.get("role") or ""),
            recorded_by=str(args.get("recorded_by") or ""),
            hot_root=self._config.hot_root,
            path_style=self._config.path_style,
        )
        return receipt.to_dict()


def _parse_nonneg_int(args: dict[str, Any], key: str, default: int) -> int:
    raw = args.get(key)
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        raise ValueError(f"{key} must be a non-negative integer, got {raw!r}")
    return raw


def _jsonrpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _jsonrpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": code, "message": message},
    }


def serve_stdio(
    config: EngineConfig,
    *,
    allow_cold_ingest: bool = False,
    stdin: Optional[TextIO] = None,
    stdout: Optional[TextIO] = None,
    recall_runner: Any = None,
) -> None:
    """Serve newline-delimited JSON-RPC 2.0 MCP requests over stdio until EOF."""
    in_stream = stdin if stdin is not None else sys.stdin
    out_stream = stdout if stdout is not None else sys.stdout
    server = McpServer(
        config,
        allow_cold_ingest=allow_cold_ingest,
        recall_runner=recall_runner,
    )

    while True:
        try:
            raw_line = in_stream.readline()
        except UnicodeDecodeError as exc:
            resp: Optional[dict[str, Any]] = _jsonrpc_error(
                None, -32700, f"Parse error (invalid UTF-8): {exc}"
            )
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
            continue
        if not raw_line:
            break
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = _jsonrpc_error(None, -32700, f"Parse error: {exc}")
        else:
            try:
                resp = server.handle_request(req)
            except Exception as exc:  # pragma: no cover - defensive server boundary
                req_id = req.get("id") if isinstance(req, dict) else None
                is_notif = isinstance(req, dict) and "id" not in req
                resp = (
                    None
                    if is_notif
                    else _jsonrpc_error(req_id, -32603, f"Internal error: {exc}")
                )
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
