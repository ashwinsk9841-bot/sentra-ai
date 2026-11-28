"""Regression tests for sentinel.config placeholder handling.

A fresh clone copies ``.env.example`` to ``.env``. Any value that is still an
obvious placeholder must resolve to "unset", otherwise the app reports an
unreachable backend as configured, or warns that SUPABASE_URL is set without a
key. Real credentials must never be suppressed.
"""

from __future__ import annotations

import pytest

from sentinel.config import sanitize


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        None,
        "your-key",
        "your-api-key",
        "your-supabase-anon-key",
        "your-supabase-key",
        "your-supabase-service-key",
        "your-llm-api-key",
        "your-agent-ingest-key",
        "your-project.supabase.co",
        "your-backend.onrender.com",
        "https://your-project.supabase.co",
        "https://your-backend.onrender.com",
        "https://example.com",
        "https://placeholder.app",
        "https://changeme.internal",
        "none",
        "null",
        "changeme",
    ],
)
def test_placeholders_are_treated_as_unset(raw: object) -> None:
    assert sanitize(raw) is None


@pytest.mark.parametrize(
    "raw",
    [
        # Real project hosts, including ones that merely look suspicious.
        "https://abcdefghijklmnop.supabase.co",
        "https://prod-db.abc.supabase.co",
        "https://sentra-api.onrender.com",
        "https://staging-api.onrender.com",
        # "test"/"fake" are common in real hostnames and must survive, because
        # silently falling back to SQLite in production is worse than a warning.
        "https://test-abc.supabase.co",
        "https://fake-data.onrender.com",
        "https://api.openai.com/v1",
        "sk-proj-abc123",
        "gpt-4o-mini",
    ],
)
def test_real_values_are_preserved(raw: str) -> None:
    assert sanitize(raw) == raw


def test_surrounding_whitespace_and_quotes_are_stripped() -> None:
    assert sanitize('  "https://sentra-api.onrender.com"  ') == "https://sentra-api.onrender.com"


def test_env_example_produces_no_configuration_problems(
    tmp_path: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Copying .env.example verbatim must yield a clean local configuration."""
    import pathlib

    from sentinel.config import build_settings, reload_settings

    source = pathlib.Path(__file__).resolve().parent.parent / ".env.example"
    (pathlib.Path(str(tmp_path)) / ".env").write_text(
        source.read_text(encoding="utf-8"), encoding="utf-8"
    )

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("SENTINEL_DOTENV_LOADED", raising=False)
    monkeypatch.setattr("sentinel.config.Path.cwd", lambda: pathlib.Path(str(tmp_path)))
    settings = reload_settings()
    try:
        assert settings.validate_runtime() == []
        assert settings.supabase_configured is False
        assert settings.llm_configured is False
        assert settings.agent_ingest_configured is False
        assert settings.primary_backend == "local-sqlite"
    finally:
        reload_settings()


def test_supabase_requires_service_role_key(monkeypatch: pytest.MonkeyPatch) -> None:
    from sentinel.config import build_settings

    monkeypatch.setenv("SUPABASE_URL", "https://abcdefghijklmnop.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")
    monkeypatch.delenv("SUPABASE_SERVICE_KEY", raising=False)
    settings = build_settings()
    problems = settings.validate_runtime()
    assert any("SUPABASE_SERVICE_KEY" in str(problem) for problem in problems)


@pytest.mark.parametrize(
    ("role", "expected"),
    [("anon", False), ("service_role", True)],
)
def test_service_key_role_is_verified_from_jwt(role: str, expected: bool) -> None:
    import base64
    import json

    from sentinel.services.monitoring import _service_key_check

    payload = base64.urlsafe_b64encode(json.dumps({"role": role}).encode()).decode().rstrip("=")
    ok, detail = _service_key_check(f"header.{payload}.signature")
    assert ok is expected


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://abcdefghijklmnop.supabase.co",
            "https://abcdefghijklmnop.supabase.co",
        ),
        (
            "https://abcdefghijklmnop.supabase.co/",
            "https://abcdefghijklmnop.supabase.co",
        ),
        (
            "https://abcdefghijklmnop.supabase.co/rest/v1",
            "https://abcdefghijklmnop.supabase.co",
        ),
        (
            "https://abcdefghijklmnop.supabase.co/rest/v1/",
            "https://abcdefghijklmnop.supabase.co",
        ),
        (
            "https://abcdefghijklmnop.supabase.co/rest/v1/rest/v1",
            "https://abcdefghijklmnop.supabase.co",
        ),
        (
            "https://gateway.my-proxy.net/proxy/rest/v1/",
            "https://gateway.my-proxy.net/proxy",
        ),
        (
            "https://abcdefghijklmnop.supabase.co/auth/v1",
            "https://abcdefghijklmnop.supabase.co",
        ),
        (
            "https://abcdefghijklmnop.supabase.co?x=1#frag",
            "https://abcdefghijklmnop.supabase.co",
        ),
    ],
)
def test_supabase_url_is_normalized_to_project_root(raw: str, expected: str) -> None:
    from sentinel.config import sanitize_supabase_url

    assert sanitize_supabase_url(raw) == expected


def test_build_settings_normalizes_supabase_url(monkeypatch: pytest.MonkeyPatch) -> None:
    from sentinel.config import build_settings

    monkeypatch.setenv(
        "SUPABASE_URL", "https://abcdefghijklmnop.supabase.co/rest/v1/"
    )
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")
    settings = build_settings()
    assert settings.supabase_url == "https://abcdefghijklmnop.supabase.co"


@pytest.fixture
def isolated_storage_env(monkeypatch: pytest.MonkeyPatch, tmp_path: object) -> object:
    monkeypatch.setenv("SENTINEL_DOTENV_LOADED", "1")
    for name in (
        "SENTINEL_DATA_DIR",
        "SUPABASE_URL",
        "SUPABASE_KEY",
        "SUPABASE_ANON_KEY",
        "SUPABASE_SERVICE_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    return tmp_path


def test_writable_data_dir_is_used_without_fallback(
    isolated_storage_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from sentinel.config import build_settings

    data_dir = Path(str(isolated_storage_env)) / "data"
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(data_dir))
    settings = build_settings()
    assert settings.data_dir == data_dir
    assert settings.ephemeral_data is False
    assert data_dir.is_dir()


def test_unwritable_data_dir_uses_ephemeral_storage_with_supabase(
    isolated_storage_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from sentinel.config import build_settings

    blocked = Path(str(isolated_storage_env)) / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(blocked))
    monkeypatch.setenv("SUPABASE_URL", "https://abcdefghijklmnop.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")
    monkeypatch.setattr(
        "sentinel.config.tempfile.gettempdir", lambda: str(isolated_storage_env)
    )
    settings = build_settings()
    assert settings.data_dir != blocked
    assert settings.data_dir.parent == Path(str(isolated_storage_env))
    assert settings.data_dir.name.startswith("sentra-ai-")
    assert settings.data_dir.is_dir()
    assert settings.ephemeral_data is True
    assert not any(
        "Ephemeral local storage" in str(problem) for problem in settings.validate_runtime()
    )
    row = next(item for item in settings.public_summary() if item["Setting"] == "Local storage")
    assert row["Value"] == "ephemeral"
    assert row["Status"] == "OK"


def test_unwritable_data_dir_with_existing_data_fails_closed(
    isolated_storage_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from sentinel.config import build_settings
    from sentinel.exceptions import ConfigurationError

    blocked = Path(str(isolated_storage_env)) / "blocked"
    blocked.mkdir()
    (blocked / "sentinel_local.db").write_text("existing data", encoding="utf-8")
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(blocked))
    monkeypatch.setenv("SUPABASE_URL", "https://abcdefghijklmnop.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")
    monkeypatch.setattr("sentinel.config._is_writable_dir", lambda path: False)
    with pytest.raises(ConfigurationError, match="may contain data"):
        build_settings()


def test_unreadable_data_dir_fails_closed(
    isolated_storage_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from sentinel.config import build_settings
    from sentinel.exceptions import ConfigurationError

    blocked = Path(str(isolated_storage_env)) / "blocked"
    blocked.mkdir()
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(blocked))
    monkeypatch.setenv("SUPABASE_URL", "https://abcdefghijklmnop.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")
    monkeypatch.setattr("sentinel.config._is_writable_dir", lambda path: False)

    def denied(path: Path) -> object:
        raise PermissionError("access denied")

    monkeypatch.setattr(Path, "iterdir", denied)
    with pytest.raises(ConfigurationError, match="may contain data"):
        build_settings()


def test_unwritable_data_dir_without_supabase_fails_closed(
    isolated_storage_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from sentinel.config import build_settings
    from sentinel.exceptions import ConfigurationError

    blocked = Path(str(isolated_storage_env)) / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(blocked))
    with pytest.raises(ConfigurationError, match="not writable"):
        build_settings()


def test_health_reports_ephemeral_local_storage(
    isolated_storage_env: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pathlib import Path

    from sentinel.config import build_settings
    from sentinel.database.repository import BackendHealth
    from sentinel.services import monitoring

    blocked = Path(str(isolated_storage_env)) / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    monkeypatch.setenv("SENTINEL_DATA_DIR", str(blocked))
    monkeypatch.setenv("SUPABASE_URL", "https://abcdefghijklmnop.supabase.co")
    monkeypatch.setenv("SUPABASE_KEY", "anon-key")
    monkeypatch.setattr(
        "sentinel.config.tempfile.gettempdir", lambda: str(isolated_storage_env)
    )
    settings = build_settings()

    class Repo:
        def health(self) -> BackendHealth:
            return BackendHealth(name="supabase", connected=True, detail="reachable")

        def table_counts(self) -> dict[str, int]:
            return {}

    class Rag:
        def stats(self) -> dict[str, object]:
            return {
                "vector_store": {"backend": "numpy", "vectors": 0},
                "embedder": {"provider": "local", "dimension": 384},
            }

    monkeypatch.setattr(
        "sentinel.ai.llm.llm_health",
        lambda settings: {"connected": False, "detail": "disabled"},
    )
    monkeypatch.setattr("sentinel.database.repository_health", lambda settings: {})
    service = monitoring.MonitoringService.__new__(monitoring.MonitoringService)
    service.settings = settings
    service.repo = Repo()
    service.rag = Rag()
    check = next(item for item in service.health()["checks"] if item["name"] == "Local storage")
    assert check["ok"] is True
    assert check["detail"].startswith("ephemeral")
