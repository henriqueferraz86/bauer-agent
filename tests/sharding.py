"""Divide a suíte entre máquinas do CI: ``BAUER_TEST_SHARD=2/4`` roda a parte 2.

A parte sai do nome do teste sem os parâmetros, então cada máquina decide
sozinha e o conjunto das partes é sempre a suíte inteira. Sem a variável, tudo
roda. Valor inválido é erro: ignorá-lo deixaria testes de fora em silêncio.
"""

from __future__ import annotations

import re
import zlib


def parse_shard(raw: str) -> tuple[int, int] | None:
    if not raw.strip():
        return None
    match = re.fullmatch(r"(\d+)/(\d+)", raw.strip())
    if match is None or not 1 <= int(match[1]) <= int(match[2]):
        raise ValueError(f"BAUER_TEST_SHARD inválido: {raw!r} (use, por exemplo, 2/4)")
    return int(match[1]), int(match[2])


def shard_of(nodeid: str, total: int) -> int:
    name = nodeid.split("[", 1)[0].replace("\\", "/")
    return zlib.crc32(name.encode("utf-8")) % total + 1
