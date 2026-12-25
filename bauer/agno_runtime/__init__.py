"""Entrada governada para execuções pelo Agno (plano 069).

- ``governance``: admissão, aprovação, gates e registro do run.
- ``entry``: ``run_governed`` e ``continue_governed``, usados pelos front-ends.
- ``hooks``: o que precisa valer dentro de cada ``Agent.run``.
"""

from .entry import CANCELLED, FAILED, GovernedResult, continue_governed, run_governed
from .governance import (
    Governance,
    GovernanceStateError,
    GovernanceWiringError,
    build_governance,
    evaluator_from_config,
    require_governance,
)
from .schemas import RunOutcome, RunRequest

__all__ = [
    "CANCELLED", "FAILED", "Governance", "GovernanceStateError", "GovernanceWiringError",
    "GovernedResult", "RunOutcome", "RunRequest", "build_governance", "continue_governed",
    "evaluator_from_config",    "require_governance", "run_governed",
]
