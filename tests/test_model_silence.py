"""Modelo que mantém a conexão aberta sem responder: parar, limite e silêncio têm de valer."""

from __future__ import annotations

import threading
import time

import pytest

from bauer import provider_retry
from bauer.core.runtime import agno_models as am
from bauer.execution_control import ExecutionControl


class Model:
    """Só o ponto em que o Agno fala com o provider."""

    def __init__(self, *answers):
        self.answers, self.calls, self.gate = list(answers), 0, threading.Event()

    def process_response_stream(self, **_kwargs):
        self.calls += 1
        for item in self.answers.pop(0):
            if item is None:
                self.gate.wait(20)
                return
            yield item


class Delta:
    content = "oi"


@pytest.fixture
def model(monkeypatch):
    monkeypatch.setattr(am, "_POLL_S", 0.02)
    monkeypatch.setattr(provider_retry, "retry_delay_s", lambda _attempt: 0.01)
    built = []

    def build(*answers):
        built.append(Model(*answers))
        am._retry_transient_calls(built[-1], None)
        return built[-1]

    yield build
    for item in built:
        item.gate.set()


def test_stop_cuts_a_silent_model(model):
    silent, control = model([Delta(), None]), ExecutionControl()
    threading.Timer(0.1, control.request_cancel).start()
    started = time.monotonic()
    with control.activate(), pytest.raises(provider_retry.ProviderRetryInterrupted, match="cancelled"):
        list(silent.process_response_stream())
    assert time.monotonic() - started < 5


def test_limit_is_checked_while_the_model_is_silent(model):
    silent = model([None])
    end = time.monotonic() + 0.1
    control = ExecutionControl(check_callback=lambda: "budget_exhausted" if time.monotonic() > end else None)
    with control.activate(), pytest.raises(provider_retry.ProviderRetryInterrupted, match="budget_exhausted"):
        list(silent.process_response_stream())


def test_silence_repeats_the_call_only_if_nothing_was_said(model, monkeypatch):
    monkeypatch.setattr(am, "MODEL_SILENCE_S", 0.1)
    first, answer = model([None], [Delta()]), Delta()
    with ExecutionControl().activate():
        assert len(list(first.process_response_stream())) == 1 and first.calls == 2
        half = model([answer, None], [answer])
        with pytest.raises(TimeoutError, match="sem responder") as error:
            list(half.process_response_stream())
    assert half.calls == 1 and provider_retry.is_transient_failure(error.value)


def test_reads_one_piece_at_a_time_and_keeps_errors(model):
    broken = model([Delta()])
    broken.answers = [iter([Delta(), Delta()])]
    with ExecutionControl().activate():
        stream = broken.process_response_stream()
        next(stream)
        time.sleep(0.05)
        assert broken.answers == [] and stream is not None
        stream.close()

        def fails(**_kwargs):
            raise ValueError("400")
            yield

        other = Model()
        other.process_response_stream = fails
        am._retry_transient_calls(other, None)
        with pytest.raises(ValueError, match="400"):
            list(other.process_response_stream())
