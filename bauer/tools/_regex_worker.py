"""Varredura de arquivos por regex — usada em processo e como subprocesso.

O motor ``re`` da stdlib segura o GIL durante o casamento: um padrão com
backtracking catastrófico (``(a+)+$``) congela TODAS as threads do processo, e
nenhum timeout baseado em thread consegue agir. Por isso o padrão vindo do
modelo roda num processo separado, que pode ser morto.

Executado como script (``python -I -S _regex_worker.py``): só stdlib aqui, e
nenhum import do pacote ``bauer``.
"""

from __future__ import annotations

import json
import re
import sys


def scan(files: list[str], pattern: str, flags: int, limit: int) -> list[tuple[int, int, str]]:
    """Retorna até ``limit`` ocorrências como (índice do arquivo, linha, texto)."""
    compiled = re.compile(pattern, flags)
    hits: list[tuple[int, int, str]] = []
    for index, name in enumerate(files):
        try:
            with open(name, encoding="utf-8", errors="replace") as handle:
                text = handle.read()
        except OSError:
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if compiled.search(line):
                hits.append((index, number, line.strip()))
                if len(hits) >= limit:
                    return hits
    return hits


def main() -> None:
    request = json.loads(sys.stdin.buffer.read())
    hits = scan(request["files"], request["pattern"], request["flags"], request["limit"])
    # ensure_ascii (default) mantém a saída independente do encoding do console.
    sys.stdout.write(json.dumps(hits))


if __name__ == "__main__":
    main()
