"""Erro comum do quadro, separado para evitar importação em círculo."""


class WorkspaceError(Exception):
    """Falha ao ler ou alterar o quadro."""
