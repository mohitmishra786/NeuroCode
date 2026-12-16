"""
NeuroCode Test Configuration.

Pytest fixtures and configuration.
Requires Python 3.11+.
"""

import asyncio
import os
import subprocess
import time
import uuid
import warnings
from collections.abc import Generator, Iterator
from pathlib import Path

import pytest

from graph_db.neo4j_client import Neo4jClient
from utils.config import get_settings

NEO4J_IT_IMAGE = "neo4j:5.26-community"
NEO4J_IT_PASSWORD = "neurocode-integration"
_READY_TIMEOUT_SECONDS = 120.0
_PROBE_INTERVAL_SECONDS = 0.25


def _docker_available() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=10
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _redact(text: str) -> str:
    """Hide integration credentials before any docker output is reported."""
    if not text:
        return ""
    return text.replace(NEO4J_IT_PASSWORD, "[REDACTED]")


def _container_status(container_id: str) -> str:
    try:
        result = subprocess.run(
            ["docker", "inspect", "-f", "{{.State.Status}}", container_id],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"inspect-failed: {exc}"
    if result.returncode != 0:
        detail = _redact((result.stderr or result.stdout or "").strip())
        return f"missing ({detail})" if detail else "missing"
    return result.stdout.strip() or "unknown"


def _container_logs(container_id: str) -> str:
    try:
        logs = subprocess.run(
            ["docker", "logs", container_id],
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return f"(docker logs failed: {exc})"
    combined = (logs.stdout or "") + (logs.stderr or "")
    return _redact(combined[-4000:])


def _published_bolt_port(container_id: str) -> int | None:
    """Read the loopback port Docker assigned for Bolt. None if unpublished."""
    try:
        result = subprocess.run(
            ["docker", "port", container_id, "7687/tcp"],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.splitlines():
        published = line.strip()
        if published.startswith("127.0.0.1:"):
            host_port = published.rsplit(":", 1)[-1]
            if host_port.isdigit():
                return int(host_port)
    return None


def _remove_container(container_id: str) -> None:
    try:
        subprocess.run(
            ["docker", "rm", "-f", container_id],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired):
        return


def _start_disposable_neo4j() -> tuple[str, int, str]:
    """Start one uniquely named container and return ID, port, and redacted stderr.

    A non-zero docker exit is a launch failure. Callers skip only when Docker
    itself is unavailable.
    """
    name = f"neurocode-it-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        proc = subprocess.run(
            [
                "docker", "run", "-d", "--rm",
                "--name", name,
                "-p", "127.0.0.1::7687",
                "-e", f"NEO4J_AUTH=neo4j/{NEO4J_IT_PASSWORD}",
                NEO4J_IT_IMAGE,
            ],
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        pytest.fail(
            "Disposable Neo4j container failed to start "
            f"(docker invocation error: {exc}). "
            "Docker is available; this is a launch failure, not a skip."
        )
    stderr = _redact(proc.stderr or "")
    if proc.returncode != 0:
        pytest.fail(
            "Disposable Neo4j container failed to start "
            f"(docker exit {proc.returncode}). "
            "Docker is available; this is a launch failure, not a skip.\n"
            f"{stderr}"
        )
    container_id = (proc.stdout or "").strip()
    if not container_id:
        pytest.fail(
            "docker run exited 0 without a container ID.\n" + stderr
        )
    port = _published_bolt_port(container_id)
    if port is None:
        logs = _container_logs(container_id)
        _remove_container(container_id)
        pytest.fail(
            "Docker did not publish a loopback port for 7687/tcp.\n"
            f"{stderr}\n{logs}"
        )
    return container_id, port, stderr


def _wait_until_bolt_ready(container_id: str, uri: str, start_stderr: str) -> None:
    """Probe Bolt until Neo4j accepts a connection or the container dies.

    The interval between probes only avoids a busy loop. Readiness is a
    successful authentication probe, never a fixed sleep.
    """
    deadline = time.monotonic() + _READY_TIMEOUT_SECONDS
    status = "unknown"
    while time.monotonic() < deadline:
        status = _container_status(container_id)
        if status not in {"created", "running"}:
            pytest.fail(_readiness_failure(container_id, start_stderr, status))
        if asyncio.run(_probe_neo4j(uri)):
            return
        time.sleep(_PROBE_INTERVAL_SECONDS)
    status = _container_status(container_id)
    pytest.fail(_readiness_failure(container_id, start_stderr, status))


def _readiness_failure(container_id: str, start_stderr: str, status: str) -> str:
    return (
        "Disposable Neo4j did not become ready "
        f"(container {container_id[:12]}, status {status}).\n"
        f"docker run stderr:\n{start_stderr or '(empty)'}\n"
        f"container logs:\n{_container_logs(container_id)}"
    )


async def _probe_neo4j(uri: str) -> bool:
    """Try to connect with the integration credentials."""
    settings = get_settings()
    old = (settings.neo4j.uri, settings.neo4j.user, settings.neo4j.password)
    settings.neo4j.uri = uri
    settings.neo4j.user = "neo4j"
    settings.neo4j.password = NEO4J_IT_PASSWORD
    client = Neo4jClient()
    try:
        return await client.connect(timeout=3.0)
    finally:
        await client.close()
        settings.neo4j.uri, settings.neo4j.user, settings.neo4j.password = old


@pytest.fixture(scope="module")
def neo4j_uri() -> Iterator[str]:
    """Start a disposable Neo4j container and wait until Bolt is ready.

    Shared by every integration suite that needs a real database. Skipped
    automatically when Docker is unavailable; removed on teardown.
    """
    if not _docker_available():
        pytest.skip("Docker unavailable; disposable Neo4j integration skipped")

    container_id, port, start_stderr = _start_disposable_neo4j()
    uri = f"bolt://127.0.0.1:{port}"
    if start_stderr.strip():
        warnings.warn(
            "Disposable Neo4j docker run wrote to stderr:\n" + start_stderr,
            stacklevel=1,
        )
    try:
        _wait_until_bolt_ready(container_id, uri, start_stderr)
        yield uri
    finally:
        _remove_container(container_id)


@pytest.fixture(scope="session")
def event_loop() -> Generator[asyncio.AbstractEventLoop, None, None]:
    """Create event loop for async tests."""
    loop = asyncio.new_event_loop()
    yield loop
    loop.close()


@pytest.fixture
def sample_python_code() -> str:
    """Sample Python code for testing."""
    return '''"""Sample module docstring."""

import os
from typing import List, Optional

class BaseClass:
    """A base class."""
    
    class_var: int = 42
    
    def __init__(self, name: str) -> None:
        """Initialize the class."""
        self.name = name
        self._private = None
    
    def method(self, value: int) -> str:
        """A simple method."""
        return str(value * 2)


class DerivedClass(BaseClass):
    """A derived class."""
    
    def __init__(self, name: str, count: int = 0) -> None:
        super().__init__(name)
        self.count = count
    
    async def async_method(self) -> List[str]:
        """An async method."""
        return [self.name] * self.count
    
    @property
    def display_name(self) -> str:
        """Property example."""
        return f"{self.name} ({self.count})"


def standalone_function(x: int, y: int = 10) -> int:
    """A standalone function."""
    result = x + y
    return result


async def async_generator(n: int):
    """Async generator function."""
    for i in range(n):
        yield i


# Module-level constants
CONSTANT_VALUE = 100
_PRIVATE_CONSTANT = "secret"
'''


@pytest.fixture
def temp_python_file(tmp_path: Path, sample_python_code: str) -> Path:
    """Create a temporary Python file for testing."""
    file_path = tmp_path / "sample.py"
    file_path.write_text(sample_python_code)
    return file_path


@pytest.fixture
def temp_package(tmp_path: Path, sample_python_code: str) -> Path:
    """Create a temporary Python package for testing."""
    package_dir = tmp_path / "sample_package"
    package_dir.mkdir()
    
    # Create __init__.py
    init_file = package_dir / "__init__.py"
    init_file.write_text('"""Package init."""\n\nfrom .module import DerivedClass\n')
    
    # Create module.py
    module_file = package_dir / "module.py"
    module_file.write_text(sample_python_code)
    
    # Create subpackage
    subpackage_dir = package_dir / "sub"
    subpackage_dir.mkdir()
    
    sub_init = subpackage_dir / "__init__.py"
    sub_init.write_text('"""Subpackage."""\n')
    
    sub_module = subpackage_dir / "helper.py"
    sub_module.write_text('''"""Helper module."""

def helper_function(value: str) -> str:
    """A helper function."""
    return value.upper()
''')
    
    return package_dir
