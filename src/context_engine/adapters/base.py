"""Recall adapter protocol and backend selector.

Decouples :mod:`context_engine.packs.compiler`, :mod:`context_engine.core.cadence`,
and :mod:`context_engine.cli` from any single recall implementation so both the
external ``qmd`` adapter and the built-in ``local_sqlite`` FTS5 adapter present
one uniform contract.
"""
from __future__ import annotations

from typing import Any, Optional, Protocol, runtime_checkable

from ..models import EngineConfig, QmdConfig
from . import qmd as qmd_adapter


@runtime_checkable
class RecallAdapter(Protocol):
    """Uniform interface implemented by recall/reindex backends."""

    backend_name: str

    def collection_roots(self) -> dict[str, str]:
        """Return explicit collection-name -> root-directory mapping for hydration."""
        ...

    def probe(self) -> dict[str, Any]:
        """Return ``{"available": bool, "detail": str, ...}`` without mutating."""
        ...

    def recall(
        self,
        query: str,
        *,
        include_cold: bool = True,
    ) -> dict[str, Any]:
        """Return ``{"ok": bool, "hot": [...], "cold": [...], "tiers": [...]}``."""
        ...

    def reindex(self, *, apply: bool = True) -> dict[str, Any]:
        """Plan (``apply=False``) or execute (``apply=True``) a recall index rebuild."""
        ...


class QmdRecallAdapter:
    """``RecallAdapter`` wrapper over :mod:`context_engine.adapters.qmd`."""

    backend_name: str = "qmd"

    def __init__(
        self,
        qmd: QmdConfig,
        *,
        runner: Optional[qmd_adapter.Runner] = None,
    ) -> None:
        self._qmd = qmd
        self._runner = runner

    def collection_roots(self) -> dict[str, str]:
        return dict(self._qmd.collection_roots)

    def probe(self) -> dict[str, Any]:
        return qmd_adapter.probe(qmd=self._qmd, runner=self._runner)

    def recall(self, query: str, *, include_cold: bool = True) -> dict[str, Any]:
        return qmd_adapter.recall(
            query,
            qmd=self._qmd,
            runner=self._runner,
            include_cold=include_cold,
        )

    def reindex(self, *, apply: bool = True) -> dict[str, Any]:
        return qmd_adapter.reindex(
            qmd=self._qmd,
            runner=self._runner,
            apply=apply,
        )


def get_recall_adapter(
    config: EngineConfig,
    *,
    runner: Optional[qmd_adapter.Runner] = None,
) -> RecallAdapter:
    """Return the configured :class:`RecallAdapter` for ``config``.

    When an explicit ``runner`` is injected, routes through :class:`QmdRecallAdapter`
    to preserve backward compatibility with injected-runner tests.
    """
    if runner is not None or config.recall.backend == "qmd":
        return QmdRecallAdapter(config.qmd, runner=runner)
    if config.recall.backend == "local_sqlite":
        from .local_sqlite import LocalSqliteAdapter

        return LocalSqliteAdapter(config)
    raise ValueError(
        f"unsupported recall backend {config.recall.backend!r}; "
        "expected 'qmd' or 'local_sqlite'"
    )
