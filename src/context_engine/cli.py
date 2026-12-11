"""``context-engine`` command-line interface.

Commands::

    context-engine doctor
    context-engine observe   [--config CFG]
    context-engine delta     [--config CFG]
    context-engine baseline  [--config CFG] [--apply]
    context-engine cadence   [--config CFG] [--dry-run | --apply]
    context-engine pack --project P --role R --task "..." [--config CFG] [--out FILE]
    context-engine audit hot [--config CFG]

``doctor`` and ``pack`` run without a config so the tool is always inspectable.
The scan/audit commands (``observe``, ``delta``, ``audit hot``, and the
``baseline``/``cadence`` dry-runs) need corpus read paths via ``--config`` — they
cannot inspect a corpus whose location is unknown. The ``--apply`` mutators
(``baseline --apply``, ``cadence --apply``) additionally call the fail-safe gate
and refuse to run without a fully-configured corpus.
"""
from __future__ import annotations

import argparse
import json
import sys
from typing import Optional

from . import __version__
from .config import ConfigError, load_or_find, load_project_config, require_configured
from .models import EngineConfig, PackRequest, validate_admissibility
from .utils.locks import CorpusLockError

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _need(cfg: EngineConfig, *field_names: str) -> None:
    """Raise ConfigError if any named config path is unset (read-path check)."""
    missing = [f for f in field_names if not getattr(cfg, f)]
    if missing:
        raise ConfigError(
            "missing required config path(s) for this command: "
            + ", ".join(missing) + ". Provide them via --config."
        )


def _emit(obj, as_json: bool) -> None:
    if as_json:
        print(json.dumps(obj, indent=2, ensure_ascii=False, default=str))
    else:
        print(obj)


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_doctor(args) -> int:
    from .adapters.base import get_recall_adapter

    cfg = load_or_find(args.config)
    report: dict = {
        "context_engine_version": __version__,
        "python": sys.version.split()[0],
    }

    # PyYAML
    try:
        import yaml  # noqa: F401
        report["pyyaml"] = "ok"
    except Exception as exc:  # pragma: no cover
        report["pyyaml"] = f"MISSING: {exc}"

    # Config
    report["config_source"] = args.config or "(discovered or defaults)"
    report["configured"] = cfg.is_configured()
    report["missing_paths"] = cfg.missing_paths()

    # Recall backend
    adapter = get_recall_adapter(cfg)
    probe = adapter.probe()
    report["recall_backend"] = adapter.backend_name
    report["recall_available"] = probe["available"]
    report["recall_detail"] = probe["detail"]
    # Preserve legacy qmd_* keys for existing callers
    report["qmd_available"] = probe["available"]
    report["qmd_detail"] = probe["detail"]

    ok = report["pyyaml"] == "ok"
    if args.json:
        report["status"] = "ok" if ok else "degraded"
        _emit(report, True)
    else:
        print(f"context-engine {report['context_engine_version']}  (doctor)")
        print(f"  python            : {report['python']}")
        print(f"  PyYAML            : {report['pyyaml']}")
        print(f"  config source     : {report['config_source']}")
        print(f"  corpus configured : {report['configured']}"
              + ("" if report["configured"]
                 else f" (missing: {', '.join(report['missing_paths'])})"))
        print(f"  recall backend    : {adapter.backend_name} — "
              f"{'available' if probe['available'] else 'NOT available'}"
              f" — {probe['detail']}")
        print()
        print("  doctor status     : " + ("OK" if ok else "DEGRADED"))
        if not report["configured"]:
            print("  note: read-only commands work; mutating commands need a "
                  "configured corpus (--config).")
        if not probe["available"]:
            print("  note: run `context-engine reindex --apply` (for local_sqlite) "
                  "or point at qmd to enable live recall; packs and tests work without it.")
    return 0 if ok else 1

def cmd_observe(args) -> int:
    from .core import cadence

    cfg = load_or_find(args.config)
    _need(cfg, "live_roots", "hot_root", "index_db", "manifests_dir")
    new = cadence.detect_readonly(cfg)
    rows = cadence.classify_new(cfg, new)
    seeded = sum(1 for r in rows if not r["aggressive"])
    queued = sum(1 for r in rows if r["aggressive"])
    out = {
        "new": len(new),
        "would_seed_near_lossless": seeded,
        "would_queue_aggressive": queued,
        "items": [{"path": r["path"], "archetype": r["archetype"],
                   "aggressive": r["aggressive"]} for r in rows],
    }
    if args.json:
        _emit(out, True)
    else:
        print(f"observe: {len(new)} new file(s) — "
              f"{seeded} near-lossless, {queued} aggressive")
        for r in rows:
            tag = "queue" if r["aggressive"] else "seed "
            print(f"  [{tag}] {r['archetype']:<20} {r['path']}")
    return 0


def cmd_delta(args) -> int:
    from .core import cadence

    cfg = load_or_find(args.config)
    _need(cfg, "live_roots", "hot_root", "index_db", "manifests_dir")
    new = cadence.detect_readonly(cfg)
    if args.json:
        _emit({"new": len(new), "items": new}, True)
    else:
        print(f"delta: {len(new)} unseen *.md")
        for f in new:
            print(f"  {f['sha256'][:16]}…  {f['path']}")
    return 0


def cmd_baseline(args) -> int:
    from .core import cadence

    cfg = load_or_find(args.config)
    _need(cfg, "live_roots", "hot_root", "index_db", "manifests_dir")
    if args.apply:
        require_configured(cfg)
    summary = cadence.baseline(cfg, apply=args.apply)
    mode = "APPLY" if args.apply else "DRY-RUN"
    if args.json:
        _emit({"mode": mode, **summary}, True)
    else:
        print(f"baseline {mode}: {summary['baselined']} file(s) "
              + ("recorded as seen" if args.apply else "would be recorded"))
    return 0


def cmd_cadence(args) -> int:
    from .core import cadence

    cfg = load_or_find(args.config)
    apply = bool(args.apply)
    # dry-run still scans the corpus, so it needs read paths
    _need(cfg, "org_root", "live_roots", "hot_root", "held_root",
          "index_db", "manifests_dir")
    if apply:
        require_configured(cfg)
    summary = cadence.run(cfg, apply=apply)
    mode = "APPLY" if apply else "DRY-RUN"
    if args.json:
        _emit({"mode": mode, **summary}, True)
    else:
        print(f"=== cadence {mode} ===")
        for k, v in summary.items():
            print(f"  {k}: {v}")
    if apply:
        has_failures = bool(summary.get("failures"))
        reindex_info = summary.get("reindex")
        has_reindex_error = (
            isinstance(reindex_info, dict) and bool(reindex_info.get("error"))
        )
        if has_failures or has_reindex_error:
            return 1
    return 0


def cmd_pack(args) -> int:
    from .adapters.base import get_recall_adapter
    from .packs.compiler import compile_pack_data
    from .packs.templates import ROLES

    cfg = load_or_find(args.config)
    if args.role not in ROLES:
        print(f"error: unknown role {args.role!r}; valid roles: {', '.join(ROLES)}",
              file=sys.stderr)
        return 2

    cli_prefer = getattr(args, "prefer_domains", None)
    if args.project_config:
        pcfg = load_project_config(args.project_config)
        request = pcfg.to_pack_request(
            project=args.project, role=args.role, task=args.task,
            objective=args.objective or None, max_hot=args.max_hot,
            max_cold=args.max_cold, max_admissibility=args.max_admissibility,
            prefer_domains=cli_prefer if cli_prefer else None)
    else:
        max_adm = validate_admissibility(
            args.max_admissibility if args.max_admissibility is not None else "internal"
        )
        request = PackRequest(
            project=args.project or "", role=args.role, task=args.task,
            objective=args.objective or "",
            max_hot=args.max_hot if args.max_hot is not None else 8,
            max_cold=args.max_cold if args.max_cold is not None else 3,
            max_admissibility=max_adm,
            prefer_domains=list(cli_prefer or []))
    if not request.project:
        print("error: --project is required unless --project-config provides project",
              file=sys.stderr)
        return 2

    # If the recall backend is unavailable, compile from empty recall so packs
    # still render (against synthetic fixtures / offline) with a stated risk.
    adapter = get_recall_adapter(cfg)
    probe = adapter.probe()
    if probe["available"]:
        payload = compile_pack_data(request, config=cfg)
    else:
        request.risks.append(
            f"Recall backend ({adapter.backend_name}) unavailable at compile time; "
            "hot/cold sections are empty. Re-run after indexing or configuring a recall backend.")
        payload = compile_pack_data(
            request, config=cfg,
            recall_results={"hot": [], "cold": [], "tiers": [], "weak_hot": True})

    markdown = payload["markdown"]
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(markdown)
        if args.json:
            _emit({**payload, "out": args.out}, True)
        else:
            print(f"wrote context pack -> {args.out}")
    else:
        if args.json:
            _emit(payload, True)
        else:
            sys.stdout.write(markdown)
    return 0


def cmd_reindex(args) -> int:
    from .adapters.base import get_recall_adapter

    cfg = load_or_find(args.config)
    if cfg.recall.backend == "local_sqlite":
        _need(cfg, "hot_root")
    adapter = get_recall_adapter(cfg)
    res = adapter.reindex(apply=bool(args.apply))
    mode = "APPLY" if args.apply else "DRY-RUN"
    if args.json:
        _emit({"mode": mode, **res}, True)
    else:
        print(f"reindex {mode} ({adapter.backend_name}): {res}")
    if args.apply and isinstance(res, dict) and res.get("error"):
        return 1
    return 0

def cmd_audit(args) -> int:
    from .audit import hot_surface
    from .core import feedback as feedback_mod

    cfg = load_or_find(args.config)
    if args.target == "feedback":
        fb_root = cfg.ingest_root or cfg.held_root or ""
        summary = feedback_mod.audit_feedback(fb_root)
        if args.json:
            _emit(summary, True)
        else:
            print(
                f"audit feedback: {summary['total']} record(s) "
                f"({summary['useful']} useful, {summary['not_useful']} not_useful)"
            )
            for item in summary["by_target"]:
                print(
                    f"  {item['not_useful']:>3} not_useful  "
                    f"{item['useful']:>3} useful  {item['target']}"
                )
        return 0
    if args.target != "hot":
        print(f"error: unknown audit target {args.target!r}", file=sys.stderr)
        return 2
    _need(cfg, "hot_root")
    assert cfg.hot_root is not None
    report = hot_surface.audit_hot(
        cfg.hot_root,
        domain_map=cfg.domain_map,
        oversize_bytes=cfg.oversize_bytes,
        near_dup_threshold=cfg.near_dup_threshold,
        max_est_tokens=cfg.chunk_max_est_tokens,
        max_chars=cfg.chunk_max_chars,
        export_prefixes=cfg.export_prefixes,
        generic_stems=cfg.generic_stems,
        strip_prefixes=cfg.near_dup_strip_prefixes,
    )
    if args.json:
        _emit(report, True)
    else:
        print(f"audit hot: {report['files']} artifact(s) — verdict "
              f"{report['verdict']}")
        for rule, n in sorted(report["findings_by_rule"].items()):
            print(f"  {n:>4}  {rule}")
    return 0 if report["verdict"] == "PASS" else 1


def cmd_mcp(args) -> int:
    from .mcp_server import serve_stdio

    try:
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sys.stdout.reconfigure(encoding="utf-8", newline="\n")  # type: ignore[union-attr]
    except Exception:
        pass
    cfg = load_or_find(args.config)
    serve_stdio(cfg, allow_cold_ingest=bool(args.allow_cold_ingest))
    return 0

# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parent = argparse.ArgumentParser(add_help=False)
    parent.add_argument("--config", help="path to a context-engine.yml config")
    parent.add_argument("--json", action="store_true",
                        help="emit machine-readable JSON")

    ap = argparse.ArgumentParser(
        prog="context-engine",
        description="A governed agentic memory / context-control engine.")
    ap.add_argument("--version", action="version",
                    version=f"context-engine {__version__}")
    sub = ap.add_subparsers(dest="command", required=True)

    sub.add_parser("doctor", parents=[parent],
                   help="report environment + backend availability"
                   ).set_defaults(func=cmd_doctor)
    sub.add_parser("observe", parents=[parent],
                   help="report new corpus files + classification preview"
                   ).set_defaults(func=cmd_observe)
    sub.add_parser("delta", parents=[parent],
                   help="report unseen *.md by sha256"
                   ).set_defaults(func=cmd_delta)

    p_base = sub.add_parser("baseline", parents=[parent],
                            help="record the current corpus as seen")
    p_base.add_argument("--apply", action="store_true",
                        help="write the cadence-seen ledger (default: dry-run)")
    p_base.set_defaults(func=cmd_baseline)

    p_cad = sub.add_parser("cadence", parents=[parent],
                           help="run the curation pipeline")
    grp = p_cad.add_mutually_exclusive_group()
    grp.add_argument("--dry-run", action="store_true",
                     help="report the plan without mutating (default)")
    grp.add_argument("--apply", action="store_true",
                     help="execute the plan and log every mutation")
    p_cad.set_defaults(func=cmd_cadence)

    p_pack = sub.add_parser("pack", parents=[parent],
                            help="compile a role-specific context pack")
    p_pack.add_argument("--project")
    p_pack.add_argument("--project-config",
                        help="optional project/profile pack defaults YAML")
    p_pack.add_argument("--role", required=True,
                        help=("orchestration | execution | verification | "
                              "research | synthesis | handoff"))
    p_pack.add_argument("--task", required=True)
    p_pack.add_argument("--objective", default="")
    p_pack.add_argument("--max-hot", type=int, default=None, dest="max_hot")
    p_pack.add_argument("--max-cold", type=int, default=None, dest="max_cold")
    p_pack.add_argument("--max-admissibility", default=None,
                        help="public | internal | private | proprietary")
    p_pack.add_argument("--prefer-domain", action="append", dest="prefer_domains",
                        default=None, help="boost hot hits in this domain (repeatable)")
    p_pack.add_argument("--out", help="write the pack to FILE (default: stdout)")
    p_pack.set_defaults(func=cmd_pack)

    p_reindex = sub.add_parser("reindex", parents=[parent],
                               help="plan or rebuild the configured recall index")
    p_reindex.add_argument("--apply", action="store_true",
                           help="rebuild the recall index (default: dry-run)")
    p_reindex.set_defaults(func=cmd_reindex)

    p_audit = sub.add_parser("audit", parents=[parent],
                             help="read-only governance audit")
    p_audit.add_argument("target", choices=["hot", "feedback"], help="audit target")
    p_audit.set_defaults(func=cmd_audit)

    p_mcp = sub.add_parser(
        "mcp",
        parents=[parent],
        help="run stdio-only Model Context Protocol server (zero network sockets)",
    )
    p_mcp.add_argument(
        "--allow-cold-ingest",
        action="store_true",
        help=(
            "expose opt-in cold-only advisory write tools (ingest_finding, "
            "record_feedback) confined beneath ingest_root (default: disabled)"
        ),
    )
    p_mcp.set_defaults(func=cmd_mcp)

    return ap

def main(argv: Optional[list[str]] = None) -> int:
    # Packs and reports use UTF-8 (em dashes, bullets); keep stdout consistent
    # across platforms/consoles when output is piped or redirected.
    try:
        sys.stdin.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[union-attr]
    except Exception:
        pass
    ap = build_parser()
    args = ap.parse_args(argv)
    try:
        return args.func(args)
    except ConfigError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    except CorpusLockError as exc:
        print(f"lock error: {exc}", file=sys.stderr)
        return 1
    except ValueError as exc:
        # e.g. a misconfigured index_db pointing at a non-sqlite file, or a bad
        # path_style — a user/config error, not a crash. Present it cleanly.
        print(f"error: {exc}", file=sys.stderr)
        return 2

if __name__ == "__main__":
    raise SystemExit(main())
