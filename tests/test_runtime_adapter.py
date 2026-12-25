from __future__ import annotations

import pytest

from bauer.core.runtime.adapters import RuntimeAdapterError
from bauer.core.runtime.adapters.factory import (
    get_runtime_adapter,
    list_runtime_adapters,
)


def test_factory_returns_agno_by_default():
    adapter = get_runtime_adapter()

    assert adapter.name == "agno"
    assert list_runtime_adapters() == ["agno"]


def test_unknown_runtime_adapter_fails_clearly():
    with pytest.raises(RuntimeAdapterError, match="not registered"):
        get_runtime_adapter("missing")
