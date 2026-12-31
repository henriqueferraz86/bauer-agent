"""Comandos Docker do autopilot isolado: uma rede sem saída e o porteiro na borda.

O container de trabalho fica em uma rede interna e sem endereço do host nela. A
única máquina que ele alcança é o porteiro, então a rede da casa fica fora do
alcance sem mudar o firewall da máquina.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from .container_runtime import ContainerLimits, _validate_image, _validate_resource_name

GATE_HOST = "porteiro"
GATE_PORT = 8080
WORKER_UID = 10001
LABEL = "bauer.autopilot"
_PARTS = ("trabalho", "porteiro", "medidor", "leitura")

_HARDENING = (
    "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges:true",
    "--restart", "no", "--tmpfs", "/tmp:rw,nosuid,nodev,size=256m",
    # Quem comanda já lê a saída; guardada também pelo Docker, ela encheria o disco sem limite.
    "--log-driver", "none",
)
#: Um arquivo só não passa disto, mesmo entre duas medições.
_MAX_FILE_BYTES = 2 * 1024**3
_METER_SECONDS = 5
# ``read`` devolve mais de 128 quando o tempo acaba, e 1 quando quem comanda sumiu.
_METER = (
    'while :; do echo "$(du -s --block-size=1 /workspace 2>/dev/null | cut -f1) '
    '$(du -s --inodes /workspace 2>/dev/null | cut -f1)"; '
    f'read -r -t {_METER_SECONDS} _; [ $? -gt 128 ] || exit 0; done'
)


@dataclass(frozen=True)
class IsolatedProject:
    run_id: str
    image: str
    token: str = field(repr=False)
    engine: str = "docker"
    limits: ContainerLimits = field(
        default_factory=lambda: ContainerLimits(cpus=2.0, memory_bytes=2 * 1024**3, pids_limit=256)
    )

    def __post_init__(self) -> None:
        _validate_image(self.image)
        _validate_resource_name(self.run_id, "run_id")
        if not self.token.isalnum():
            raise ValueError("token deve ter só letras e números")

    def name(self, part: str) -> str:
        return f"bauer-auto-{self.run_id}-{part}"

    @property
    def _label(self) -> tuple[str, str]:
        return "--label", f"{LABEL}={self.run_id}"

    def setup_commands(self) -> list[list[str]]:
        """Redes e volume; o volume nasce do root e precisa passar ao usuário do trabalho."""
        network = [self.engine, "network", "create", *self._label]
        return [
            # ``isolated``: o host não recebe endereço nesta rede; só ``--internal`` ainda o expõe.
            [*network, "--internal", "-o", "com.docker.network.bridge.gateway_mode_ipv4=isolated",
             self.name("interna")],
            [*network, self.name("saida")],
            [self.engine, "volume", "create", *self._label, self.name("trabalho")],
            [self.engine, "run", "--rm", *self._label, "--network", "none", "--cap-drop", "ALL",
             "--cap-add", "CHOWN", "--mount", self._work_mount, "--entrypoint", "chown", self.image,
             f"{WORKER_UID}:{WORKER_UID}", "/workspace"],
        ]

    @property
    def _work_mount(self) -> str:
        # Sem ``nocopy``, cada container novo devolveria a pasta vazia ao root.
        return f"type=volume,src={self.name('trabalho')},dst=/workspace,volume-nocopy=true"

    def _limits(self, cpus: float, memory: int, pids: int) -> tuple[str, ...]:
        # Sem ``--memory-swap`` igual, o container ganharia o mesmo tanto em swap.
        return ("--cpus", str(cpus), "--memory", f"{memory}b", "--memory-swap", f"{memory}b",
                "--pids-limit", str(pids))

    def gate_command(self) -> list[str]:
        """Porteiro; lê os logins da entrada padrão e entra na rede interna depois."""
        return [
            self.engine, "run", "--rm", "--interactive", "--name", self.name("porteiro"), *self._label,
            "--network", self.name("saida"), "--user", "10002:10002", *_HARDENING,
            *self._limits(1.0, 512 * 1024**2, 128), "--env", "HOME=/tmp", "--env", "BAUER_HOME=/tmp/bauer",
            "--workdir", "/app", "--entrypoint", "python", self.image, "-m", "bauer.autopilot_gate",
        ]

    def connect_gate_command(self) -> list[str]:
        return [self.engine, "network", "connect", "--alias", GATE_HOST, self.name("interna"), self.name("porteiro")]

    def worker_command(self, *command: str, env: Mapping[str, str] | None = None) -> list[str]:
        proxy = f"http://autopilot:{self.token}@{GATE_HOST}:{GATE_PORT}"
        variables = {
            "HOME": "/tmp", "BAUER_HOME": "/workspace/.bauer-home",
            "HTTPS_PROXY": proxy, "https_proxy": proxy, "NO_PROXY": GATE_HOST, "no_proxy": GATE_HOST,
            "BAUER_GATE_URL": f"http://{GATE_HOST}:{GATE_PORT}/v1", "BAUER_GATE_TOKEN": self.token,
            **(env or {}),
        }
        return [
            self.engine, "run", "--rm", "--interactive", "--name", self.name("trabalho"), *self._label,
            "--network", self.name("interna"), "--user", f"{WORKER_UID}:{WORKER_UID}", *_HARDENING,
            *self._limits(self.limits.cpus, self.limits.memory_bytes, self.limits.pids_limit),
            "--ulimit", f"fsize={_MAX_FILE_BYTES}",
            *(item for key, value in variables.items() for item in ("--env", f"{key}={value}")),
            "--mount", self._work_mount, "--workdir", "/workspace",
            "--entrypoint", command[0], self.image, *command[1:],
        ]

    def export_command(self) -> list[str]:
        """Lê o volume depois do trabalho, sem rede nenhuma."""
        return [
            self.engine, "run", "--rm", "--name", self.name("leitura"), *self._label, "--network", "none",
            "--user", f"{WORKER_UID}:{WORKER_UID}", *_HARDENING, *self._limits(1.0, 512 * 1024**2, 64),
            "--env", "HOME=/tmp", "--env", "BAUER_HOME=/tmp/bauer", "--mount", self._work_mount + ",readonly",
            "--workdir", "/app", "--entrypoint", "python", self.image, "-P", "-m", "bauer.autopilot_worker", "exportar",
        ]

    def meter_command(self) -> list[str]:
        """Mede o volume por fora: o trabalho não tem como mentir sobre o próprio tamanho."""
        return [
            self.engine, "run", "--rm", "--interactive", "--name", self.name("medidor"), *self._label,
            "--network", "none", "--user", "0:0", *_HARDENING, "--cap-add", "DAC_READ_SEARCH",
            *self._limits(0.5, 256 * 1024**2, 32), "--mount", self._work_mount + ",readonly",
            "--entrypoint", "bash", self.image, "-c", _METER,
        ]

    def volume_exists_command(self) -> list[str]:
        return [self.engine, "volume", "inspect", self.name("trabalho")]

    def kill_commands(self) -> list[list[str]]:
        return [[self.engine, "rm", "--force", "--volumes", self.name(part)] for part in _PARTS]

    def cleanup_commands(self) -> list[list[str]]:
        return [
            *self.kill_commands(),
            [self.engine, "volume", "rm", "--force", self.name("trabalho")],
            [self.engine, "network", "rm", self.name("interna"), self.name("saida")],
        ]
