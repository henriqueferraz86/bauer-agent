"""A divisão da suíte no CI não pode deixar teste de fora."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from tests.sharding import parse_shard, shard_of

WORKFLOW = Path(__file__).parent.parent / ".github" / "workflows" / "ci.yml"


def test_partes_equilibradas_e_iguais_em_todo_sistema():
    names = [f"tests/test_{i % 90}.py::test_{i}" for i in range(4000)]
    sizes = [sum(shard_of(n, 4) == part for n in names) for part in (1, 2, 3, 4)]
    assert sum(sizes) == len(names) and min(sizes) > 850
    assert shard_of("tests\\a.py::test_x[C:\\tmp]", 4) == shard_of("tests/a.py::test_x[/tmp]", 4)


@pytest.mark.parametrize("raw", ["0/4", "5/4", "1", "a/b", "1/0"])
def test_valor_invalido_e_erro(raw):
    with pytest.raises(ValueError, match="BAUER_TEST_SHARD"):
        parse_shard(raw)


def test_sem_variavel_roda_tudo():
    assert parse_shard("") is None


def test_ci_roda_todas_as_partes_em_cada_ambiente():
    matrix = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))["jobs"]["test"]["strategy"]["matrix"]
    parts: dict[tuple[str, str], list[str]] = {}
    for row in matrix["include"]:
        parts.setdefault((row["os"], row["python-version"]), []).append(row["shard"])
    assert set(parts) == {(o, p) for o in ("ubuntu-latest", "windows-latest") for p in ("3.11", "3.12")}
    for shards in parts.values():
        total = parse_shard(shards[0])[1]
        assert sorted(shards) == [f"{i}/{total}" for i in range(1, total + 1)]
