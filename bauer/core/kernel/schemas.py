"""Compatibilidade: os contratos vivem em ``bauer.agno_runtime.schemas``."""

from ...agno_runtime.schemas import RunOutcome as KernelRun
from ...agno_runtime.schemas import RunRequest as KernelRequest

__all__ = ["KernelRequest", "KernelRun"]
