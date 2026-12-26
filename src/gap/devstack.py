"""Start the whole platform on one machine, for demos, tests and CI.

    python -m gap.devstack up          # every service, until Ctrl-C
    python -m gap.devstack up --no-gateway

Client secrets are generated into .local/secrets on first run and never leave
the machine. Logs go to .local/<service>.log.
"""

from __future__ import annotations

import argparse
import os
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parents[2]
LOCAL = ROOT / ".local"
CONFIDENTIAL_CLIENTS = ("support-concierge", "refunds-specialist", "agent-gateway")


@dataclass(frozen=True)
class Service:
    name: str
    argv: list[str]
    port: int
    health: str | None = None  # HTTP path; None means "port accepts connections"


def _uvicorn(target: str, port: int, factory: bool = False) -> list[str]:
    argv = [sys.executable, "-m", "uvicorn", target, "--host", "127.0.0.1", "--port", str(port), "--log-level",
            "warning"]
    return argv + (["--factory"] if factory else [])


def agentgateway_binary() -> str | None:
    for candidate in (os.environ.get("AGENTGATEWAY_BIN"), shutil.which("agentgateway"), ROOT / "bin" / "agentgateway"):
        if candidate and Path(candidate).is_file() and os.access(candidate, os.X_OK):
            return str(candidate)
    return None


def services(with_gateway: bool = True) -> list[Service]:
    found = [
        Service("idp", _uvicorn("gap.identity.idp:create_app", 9000, factory=True), 9000, "/healthz"),
        Service("policy", _uvicorn("gap.policy.service:create_app", 9100, factory=True), 9100, "/healthz"),
        Service("orders-mcp", [sys.executable, "-m", "gap.tools.orders_server"], 9201),
        Service("refunds-mcp", [sys.executable, "-m", "gap.tools.refunds_server"], 9202),
        Service("knowledge-mcp", [sys.executable, "-m", "gap.tools.knowledge_server"], 9203),
        Service("refunds-agent", [sys.executable, "-m", "gap.agents.refunds_specialist"], 9300, "/healthz"),
        Service("concierge", _uvicorn("gap.agents.concierge:app", 8080), 8080, "/healthz"),
    ]
    if with_gateway:
        binary = agentgateway_binary()
        if binary is None:
            raise SystemExit("agentgateway not found: set AGENTGATEWAY_BIN, put it on PATH, "
                             "or run scripts/get_agentgateway.sh")
        found.append(Service("gateway", [binary, "-f", "gateway/config.yaml"], 3000))
    return found


def ensure_secrets(directory: Path = LOCAL / "secrets") -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    for client in CONFIDENTIAL_CLIENTS:
        path = directory / client
        if not path.exists():
            path.write_text(secrets.token_urlsafe(32))
            os.chmod(path, 0o600)
    session_key = directory / "gateway-session-key"  # AES-256-GCM key for MCP session ids
    if not session_key.exists():
        session_key.write_text(secrets.token_hex(32))
        os.chmod(session_key, 0o600)
    return directory


def _ready(service: Service) -> bool:
    if service.health:
        try:
            return httpx.get(f"http://127.0.0.1:{service.port}{service.health}", timeout=1.0).status_code == 200
        except httpx.HTTPError:
            return False
    with socket.socket() as sock:
        sock.settimeout(1.0)
        return sock.connect_ex(("127.0.0.1", service.port)) == 0


def _port_busy(port: int) -> bool:
    with socket.socket() as sock:
        return sock.connect_ex(("127.0.0.1", port)) == 0


@contextmanager
def running(with_gateway: bool = True, timeout: float = 30.0):
    """Start every service, wait until each answers, stop them all on exit."""
    secrets_dir = ensure_secrets()
    env = {**os.environ, "SECRETS_DIR": str(secrets_dir), "AUDIT_LOG": str(LOCAL / "audit.jsonl"),
           "SESSION_KEY": (secrets_dir / "gateway-session-key").read_text().strip(), "PYTHONUNBUFFERED": "1",
           "GAP_TRACE_FILE": os.environ.get("GAP_TRACE_FILE", str(LOCAL / "traces.jsonl")),
           "GAP_FEEDBACK_LOG": os.environ.get("GAP_FEEDBACK_LOG", str(LOCAL / "feedback.jsonl")),
           # The A2A SDK traces its internal queues (about 30 spans per call); set "true" to see them.
           "OTEL_INSTRUMENTATION_A2A_SDK_ENABLED": os.environ.get("OTEL_INSTRUMENTATION_A2A_SDK_ENABLED", "false")}
    procs: list[tuple[Service, subprocess.Popen]] = []
    try:
        for service in services(with_gateway):
            if _port_busy(service.port):
                raise RuntimeError(f"port {service.port} for {service.name} is already in use")
            log = open(LOCAL / f"{service.name}.log", "w")  # noqa: SIM115 - closed with the process
            # argv is built in this module from fixed values, never from user input.
            procs.append((service, subprocess.Popen(service.argv, cwd=ROOT, env=env, stdout=log,  # noqa: S603
                                                    stderr=subprocess.STDOUT)))
            deadline = time.monotonic() + timeout
            while not _ready(service):
                if procs[-1][1].poll() is not None or time.monotonic() > deadline:
                    raise RuntimeError(f"{service.name} did not start; see .local/{service.name}.log")
                time.sleep(0.2)
        yield {s.name: s.port for s, _ in procs}
    finally:
        for _, proc in reversed(procs):
            proc.send_signal(signal.SIGTERM)
        for _, proc in procs:
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()


def _interrupt(signum, frame) -> None:
    raise KeyboardInterrupt


def main() -> None:
    parser = argparse.ArgumentParser(prog="python -m gap.devstack")
    parser.add_argument("command", choices=["up", "secrets"])
    parser.add_argument("--no-gateway", action="store_true", help="skip agentgateway (unit-level tests only)")
    args = parser.parse_args()
    if args.command == "secrets":
        print(ensure_secrets())
        return
    with running(with_gateway=not args.no_gateway) as ports:
        for name, port in ports.items():
            print(f"  {name:<14} http://127.0.0.1:{port}")
        print("ready. Ctrl-C to stop.")
        signal.signal(signal.SIGTERM, _interrupt)  # stop the services on `kill` as well as on Ctrl-C
        try:
            signal.pause()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
