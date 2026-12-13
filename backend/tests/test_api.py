"""
Tests for API Routes.

Requires Python 3.11+.
"""

import pytest
from fastapi.testclient import TestClient

from api.main import app


@pytest.fixture
def client() -> TestClient:
    """Create a test client."""
    return TestClient(app)


class TestHealthEndpoint:
    """Test cases for health endpoint."""

    def test_health_check(self, client: TestClient) -> None:
        """Test health check returns valid response."""
        response = client.get("/health")
        assert response.status_code == 200

        data = response.json()
        assert "status" in data
        assert "version" in data


class TestGraphEndpoints:
    """Test cases for graph endpoints."""

    def test_get_root_nodes_no_db(self, client: TestClient) -> None:
        """Test root nodes endpoint without database."""
        response = client.get("/graph/root")
        # May return 503 if no database, or 200 with empty list
        assert response.status_code in [200, 503]

    def test_get_node_not_found(self, client: TestClient) -> None:
        """Test getting a non-existent node."""
        response = client.get("/graph/node/nonexistent-id")
        assert response.status_code in [404, 503]


class TestSearchEndpoints:
    """Test cases for search endpoints."""

    def test_search_empty_query(self, client: TestClient) -> None:
        """Test search with empty query."""
        response = client.get("/search?q=")
        # 422 validation if DB up; 503 if Neo4j unavailable (dependency runs first)
        assert response.status_code in [422, 503]

    def test_search_valid_query(self, client: TestClient) -> None:
        """Test search with valid query."""
        response = client.get("/search?q=test")
        # May return 503 if no database
        assert response.status_code in [200, 503]
