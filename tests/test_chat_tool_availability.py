"""Shell approval and full governed tool visibility across web chat paths."""

import json

import pytest
from fastapi.testclient import TestClient

from bauer.config_loader import ToolsSection
from bauer.core.runtime.adapters.agno_adapter import AgnoRuntimeAdapter
from bauer.server import create_app
from bauer.shell_runner import CommandResult, ShellRunner, load_learned_commands
from bauer.tool_router import ToolRouter
from bauer.tools.base import ToolError
from tests._deadlines import ANTI_HANG  # noqa: E402

from tests.turnos import como_rodada


@pytest.mark.parametrize("mode", ["agno"])
@pytest.mark.parametrize('transport', ['chat', 'stream'])
@pytest.mark.parametrize('governed', [False, True])
def test_web_chat_asks_then_learns_only_explicit_session_approval(tmp_path, monkeypatch, mode, transport, governed):
    monkeypatch.setenv('BAUER_HOME', str(tmp_path / 'home'))
    # Both transports now block on a pending approval the same way: `/chat`
    # gained the same `set_policy_approval_wait` as `/stream` (sprint 38 of
    # plans/062-agno-executor-padrao.md) to close a real gap the approval
    # test for `/chat` exposed. 30s matches what `/stream` already needed
    # here before `/chat` shared the wait.
    monkeypatch.setenv('BAUER_APPROVAL_WAIT_SECONDS', '30')
    monkeypatch.setattr('bauer.server._MEMORY_PREFETCH_ENABLED', False)
    monkeypatch.setattr('bauer.projects_registry._DEFAULT_REGISTRY', tmp_path / 'projects.json')
    workspace = tmp_path / 'project'
    workspace.mkdir()
    config = tmp_path / 'config.yaml'
    config.write_text(
        'model:\n  provider: ollama\n  name: controlled\nkernel:\n  enabled: ' + str(governed).lower() + '\n',
        encoding='utf-8',
    )
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'serve-runtime-mode.json').write_text(json.dumps({'mode': mode}), encoding='utf-8')
    runner = ShellRunner(workspace=workspace)
    router = ToolRouter(workspace=workspace, shell_runner=runner,
                        tool_allowlist=['run_command', 'calculate', 'list_dir'])
    executed = []
    seen = []

    def controlled_run(command, confirm=False):
        args = runner.validate(command, confirm=confirm)
        executed.append(args)
        return CommandResult(args, 0, 'VALIDATED', '', 1)

    monkeypatch.setattr(runner, 'run', controlled_run)

    def invoke(active_router, message):
        seen.append(message)
        if 'fake-cli' not in message:
            # A bare "sim" in another session must not itself attempt the
            # risky command — otherwise it would open its OWN pending
            # approval and hang this probe on the same policy wait as the
            # real command below.
            return 'ok'
        try:
            result = active_router.execute_native_call('run_command', {'command': 'fake-cli --version'})
        except ToolError as exc:
            result = str(exc)
        return result

    def native_turn(ctx, active_router, *args, **kwargs):
        message = '\n'.join(str(item.get('content') or '') for item in ctx.get_payload())
        result = invoke(active_router, message)
        ctx.add_assistant('Resposta vaga do modelo')
        return 'Resposta vaga do modelo', [{'tool': 'run_command', 'result': result}]

    def agno_turn(adapter, request):
        assert request['agent_spec']['tools'] == router.available_tools()
        assert 'calculate' in request['agent_spec']['tools']
        mensagem = '\n'.join([request['agent_spec']['instructions'],
                              *(str(m.get('content') or '') for m in request['history'])])
        result = invoke(adapter._build_tool_router(), mensagem)
        return {'status': 'completed', 'output': 'Resposta vaga do modelo',
                'metadata': {'tools': [{'tool_name': 'run_command', 'result': result}]}}

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", como_rodada(native_turn))
    monkeypatch.setattr(AgnoRuntimeAdapter, 'run_agent', agno_turn)
    app = create_app(model_name='controlled', applied_context=4096, client=object(), router=router,
                     system_prompt='test', sessions_dir=tmp_path / 'sessions', config_path=config,
                     api_key='', web_auth_enabled=False, rate_limit_requests=0)

    def send_async(client, message, sid=None):
        """`/chat` and `/stream` both block on a pending approval now (the
        same `_evaluate_runtime_policy` wait either transport shares), so
        both need the request run off-thread, exactly like `/stream` already
        required before `/chat` gained the same wait."""
        import threading

        payload = {'message': message}
        if sid:
            payload['session_id'] = sid

        result = {}

        def run():
            if transport == 'chat':
                result['response'] = client.post('/chat', json=payload)
            else:
                result['response'] = client.get('/stream', params=payload)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        return thread, result

    with TestClient(app) as client:
        import time

        thread, result = send_async(client, 'rode fake-cli --version', sid='pending-session')
        try:
            deadline = time.monotonic() + 30  # anti-travamento (conftest), não velocidade
            cards = []
            while time.monotonic() < deadline:
                cards = client.get('/api/obs/approvals?status=pending').json()['approvals']
                if cards:
                    break
                time.sleep(0.025)
            assert len(cards) == 1
            assert executed == [] and load_learned_commands() == set()
            # A bare yes in another session still cannot authorize this card
            # — and, per the `invoke()` guard above, does not even attempt
            # the risky command (so it cannot open a second pending card and
            # hang this synchronous probe on its own policy wait).
            other = client.post('/chat', json={'message': 'sim', 'session_id': 'other-session'})
            assert other.status_code == 200
            assert executed == [] and load_learned_commands() == set()
            assert client.post(f"/api/approvals/{cards[0]['id']}/approve", json={'scope': 'always'}).status_code == 200
            thread.join(30)
            assert not thread.is_alive()
            response = result['response']
            assert response.status_code == 200, getattr(response, 'text', '')
            if transport == 'stream':
                assert 'event: approval' in response.text
            else:
                assert response.json()['response']
            assert executed == [['fake-cli', '--version']]
            assert load_learned_commands() == {'fake-cli'}
            assert ShellRunner(workspace=workspace).validate('fake-cli --version') == ['fake-cli', '--version']
        finally:
            for card in client.get('/api/obs/approvals?status=pending').json()['approvals']:
                client.post(f"/api/approvals/{card['id']}/deny")
            thread.join(30)


def test_shell_flag_builds_the_actual_terminal(tmp_path):
    from types import SimpleNamespace
    from bauer.commands._runtime import _build_shell_runner

    assert _build_shell_runner(SimpleNamespace(tools=ToolsSection(shell_enabled=False)), tmp_path) is None
    runner = _build_shell_runner(SimpleNamespace(tools=ToolsSection(shell_enabled=True)), tmp_path)
    router = ToolRouter(workspace=tmp_path, shell_runner=runner)
    assert 'run_command' in router.available_tools()
    assert runner.safe_mode is True


@pytest.mark.parametrize("mode", ["agno"])
def test_stream_timeout_does_not_make_hidden_worker_question_approvable(tmp_path, monkeypatch, mode):
    from threading import Event

    monkeypatch.setenv('BAUER_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr('bauer.server._MEMORY_PREFETCH_ENABLED', False)
    monkeypatch.setattr('bauer.projects_registry._DEFAULT_REGISTRY', tmp_path / 'projects.json')
    monkeypatch.setattr('bauer.server._STREAM_TURN_TIMEOUT_SECONDS', 0.02)
    workspace = tmp_path / 'project'
    workspace.mkdir()
    config = tmp_path / 'config.yaml'
    config.write_text('model:\n  provider: ollama\n  name: controlled\nkernel:\n  enabled: true\n', encoding='utf-8')
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'serve-runtime-mode.json').write_text(json.dumps({'mode': mode}), encoding='utf-8')
    runner = ShellRunner(workspace=workspace)
    router = ToolRouter(workspace=workspace, shell_runner=runner, tool_allowlist=['run_command'])
    entered, release = Event(), Event()
    invocations = []

    def controlled_result(active_router):
        invocations.append(True)
        if len(invocations) == 1:
            entered.set()
            assert release.wait(timeout=ANTI_HANG), 'test did not release background turn'
            try:
                active_router.execute_native_call('run_command', {'command': 'hidden-customtool --version'})
            except ToolError as exc:
                return str(exc)
            pytest.fail('unapproved background command was executed')
        return 'resposta ao sim depois do timeout'

    def native_turn(ctx, active_router, *args, **kwargs):
        result = controlled_result(active_router)
        ctx.add_assistant('resposta controlada')
        return 'resposta controlada', [{'tool': 'run_command', 'result': result}] if len(invocations) == 1 else []

    def agno_turn(adapter, request):
        result = controlled_result(adapter._build_tool_router())
        return {'status': 'completed', 'output': 'resposta controlada', 'metadata': {
            'tools': [{'tool_name': 'run_command', 'result': result}] if len(invocations) == 1 else [],
        }}

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", como_rodada(native_turn))
    monkeypatch.setattr(AgnoRuntimeAdapter, 'run_agent', agno_turn)
    app = create_app(model_name='controlled', applied_context=4096, client=object(), router=router,
                     system_prompt='test', sessions_dir=tmp_path / 'sessions', config_path=config,
                     api_key='', web_auth_enabled=False, rate_limit_requests=0)
    with TestClient(app) as client:
        try:
            response = client.get('/stream', params={'message': 'rode hidden-customtool --version', 'session_id': 'same'})
            # A 20ms stream timeout can win before a worker is scheduled on
            # loaded CI machines. Synchronize with the hidden worker itself.
            assert entered.wait(timeout=ANTI_HANG)
            assert 'conexão foi' in response.text
            assert 'Você autoriza' not in response.text
        finally:
            release.set()
        # The session lock makes this wait for background settlement, without
        # polling/sleep. Its late question was never shown over the closed SSE.
        reply = client.post('/chat', json={'message': 'sim', 'session_id': 'same'})
        assert reply.status_code == 200, reply.text
    assert len(invocations) == 2
    assert load_learned_commands() == set()
    assert 'hidden-customtool' not in runner._runtime_allowed


@pytest.mark.parametrize("mode", ["agno"])
def test_kernel_rejection_does_not_present_an_undelivered_shell_question(tmp_path, monkeypatch, mode):
    from bauer.agno_runtime.evaluator import Evaluator, Verdict

    monkeypatch.setenv('BAUER_HOME', str(tmp_path / 'home'))
    monkeypatch.setattr('bauer.server._MEMORY_PREFETCH_ENABLED', False)
    monkeypatch.setattr('bauer.projects_registry._DEFAULT_REGISTRY', tmp_path / 'projects.json')
    config = tmp_path / 'config.yaml'
    config.write_text('model:\n  provider: ollama\n  name: controlled\nkernel:\n  enabled: true\n', encoding='utf-8')
    runtime = tmp_path / 'runtime'
    runtime.mkdir()
    (runtime / 'serve-runtime-mode.json').write_text(json.dumps({'mode': mode}), encoding='utf-8')
    runner = ShellRunner(workspace=tmp_path)
    router = ToolRouter(workspace=tmp_path, shell_runner=runner, tool_allowlist=['run_command'])
    reject = [True]
    monkeypatch.setattr(Evaluator, 'evaluate', lambda *a, **k: Verdict(not reject[0], reason='controlled rejection'))

    def controlled_result(active_router):
        if reject[0]:
            with pytest.raises(ToolError):
                active_router.execute_native_call('run_command', {'command': 'hidden-http-cli --version'})
        return 'resposta controlada'

    def native_turn(ctx, active_router, *args, **kwargs):
        result = controlled_result(active_router)
        ctx.add_assistant(result)
        return result, []

    def agno_turn(adapter, request):
        return {'status': 'completed', 'output': controlled_result(adapter._build_tool_router()), 'metadata': {'tools': []}}

    monkeypatch.setattr("bauer.core.runtime.agno_turn.run_agno_round", como_rodada(native_turn))
    monkeypatch.setattr(AgnoRuntimeAdapter, 'run_agent', agno_turn)
    app = create_app(model_name='controlled', applied_context=4096, client=object(), router=router,
                     system_prompt='test', sessions_dir=tmp_path / 'sessions', config_path=config,
                     api_key='', web_auth_enabled=False, rate_limit_requests=0)
    with TestClient(app) as client:
        failed = client.post('/chat', json={'message': 'rode hidden-http-cli --version', 'session_id': 'same'})
        assert failed.status_code == 500
        assert 'Você autoriza' not in failed.text
        reject[0] = False
        reply = client.post('/chat', json={'message': 'sim', 'session_id': 'same'})
        assert reply.status_code == 200, reply.text
    assert load_learned_commands() == set()
    assert 'hidden-http-cli' not in runner._runtime_allowed
