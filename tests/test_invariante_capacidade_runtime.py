"""O aviso sobre a capacidade do modelo descreve o que vai acontecer de fato."""

from __future__ import annotations

from types import SimpleNamespace

from bauer.runtime_capability import MODO_DE_TOOLS, aviso_de_capacidade


def test_o_modo_e_um_so():
    assert MODO_DE_TOOLS == "native"


def test_modelo_sem_capability_avisa_antes_da_tarefa_longa():
    assert "400" in aviso_de_capacidade(SimpleNamespace(supports_tools=False))


def test_modelo_desconhecido_avisa_que_nao_da_para_saber():
    assert "models.yaml" in aviso_de_capacidade(None)


def test_modelo_com_capability_nao_gera_ruido():
    assert aviso_de_capacidade(SimpleNamespace(supports_tools=True)) == ""
