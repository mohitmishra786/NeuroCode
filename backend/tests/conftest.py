"""
NeuroCode Test Configuration.

Pytest fixtures and configuration.
Requires Python 3.11+.
"""

import asyncio
import socket
import subprocess
import time
from collections.abc import Generator, Iterator
from pathlib import Path

import pytest

from graph_db.neo4j_client import Neo4jClient
from utils.config import get_settings

NEO4J_IT_IMAGE = "neo4j:5.26-community"
NEO4J_IT_PASSWORD = "neurocode-integration"
NEO4J_IT_CONTAINER = "neurocode-it"


def _docker_available() -> bool:
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, timeout=10
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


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
    port = _free_port()
    subprocess.run(
        [
            "docker", "run", "-d", "--rm",
            "--name", NEO4J_IT_CONTAINER,
            "-p", f"127.0.0.1:{port}:7687",
            "-e", f"NEO4J_AUTH=neo4j/{NEO4J_IT_PASSWORD}",
            NEO4J_IT_IMAGE,
        ],
        check=True,
        capture_output=True,
    )
    uri = f"bolt://127.0.0.1:{port}"
    try:
        deadline = time.monotonic() + 120.0
        ready = False
        while time.monotonic() < deadline and not ready:
            ready = asyncio.run(_probe_neo4j(uri))
            if not ready:
                time.sleep(2.0)
        if not ready:
            logs = subprocess.run(
                ["docker", "logs", NEO4J_IT_CONTAINER],
                capture_output=True, text=True, timeout=30,
            )
            pytest.fail(
                "Disposable Neo4j did not become ready in 120s:\n"
                + logs.stdout[-2000:]
            )
        yield uri
    finally:
        subprocess.run(
            ["docker", "rm", "-f", NEO4J_IT_CONTAINER],
            capture_output=True,
            timeout=30,
        )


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
