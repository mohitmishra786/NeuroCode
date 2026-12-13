"""
Tests for Logger performance optimizations.

Verifies that logging overhead is reduced through caching.
"""


import pytest


class TestLoggerOptimization:
    """Test cases for logger optimization."""

    def test_app_context_is_cached(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from importlib import import_module

        logger_mod = import_module("utils.logger")
        monkeypatch.setattr(logger_mod, "_app_context_cache", None)
        context = logger_mod._get_app_context()
        assert context is logger_mod._get_app_context()

    def test_sanitize_value_handles_large_objects(self) -> None:
        """Test that large objects are properly sanitized."""
        from utils.logger import _sanitize_value

        large_dict = {"data": "x" * 10000, "password": "secret"}
        result = _sanitize_value("key", large_dict)

        assert result["password"] == "***REDACTED***"
        assert result["data"] == "x" * 10000

    def test_sanitize_value_handles_deeply_nested(self) -> None:
        """Test sanitization of deeply nested structures."""
        from utils.logger import _sanitize_value

        nested = {
            "level1": {
                "level2": {
                    "api_key": "secret123",
                    "level3": {
                        "password": "deep_secret"
                    }
                }
            }
        }
        result = _sanitize_value("root", nested)

        assert result["level1"]["level2"]["api_key"] == "***REDACTED***"
        assert result["level1"]["level2"]["level3"]["password"] == "***REDACTED***"
