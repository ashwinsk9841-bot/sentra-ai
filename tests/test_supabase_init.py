from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from sentinel.database.supabase import REQUIRED_TABLES, SupabaseRepository
from sentinel.exceptions import DatabaseError


class FakeBuilder:
    def select(self, columns: str) -> "FakeBuilder":
        return self

    def limit(self, count: int) -> "FakeBuilder":
        return self

    def execute(self) -> object:
        return type("Response", (), {"data": [], "error": None})()


class FakeClient:
    def table(self, name: str) -> FakeBuilder:
        if name == "devices":
            raise DatabaseError("PGRST205: Could not find the table 'public.devices'")
        return FakeBuilder()


def test_initialise_surfaces_schema_error_with_migration_hint() -> None:
    repo = SupabaseRepository("https://abcdefghijklmnop.supabase.co", "anon-key")
    repo._client = FakeClient()
    with pytest.raises(DatabaseError) as caught:
        repo.initialise()
    message = str(caught.value)
    assert "001_supabase_core.sql" in message
    assert "002_rls_hardening.sql" in message
    assert "PGRST205" in message
    assert "devices" in message


def test_repository_normalizes_rest_url_before_building_request() -> None:
    repo = SupabaseRepository(
        "https://abcdefghijklmnop.supabase.co/rest/v1/", "anon-key"
    )
    builder = repo._select("users", "*").limit(1)
    assert repo.url == "https://abcdefghijklmnop.supabase.co"
    assert str(builder.request.path) == "https://abcdefghijklmnop.supabase.co/rest/v1/users"
    assert builder.request.params["select"] == "*"
    assert builder.request.params["limit"] == "1"


def test_initialise_uses_one_valid_rest_path_per_required_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = SupabaseRepository(
        "https://abcdefghijklmnop.supabase.co/rest/v1/", "anon-key"
    )
    paths: list[str] = []

    def capture(builder: Any, *, what: str) -> Any:
        paths.append(str(builder.request.path))
        return SimpleNamespace(data=[], error=None)

    monkeypatch.setattr(repo, "_run", capture)
    repo.initialise()
    origin = "https://abcdefghijklmnop.supabase.co/rest/v1"
    assert paths == [f"{origin}/{table}" for table in REQUIRED_TABLES]


def test_pgrst125_is_reported_as_actionable_configuration_error() -> None:
    class FailingBuilder:
        def execute(self) -> Any:
            raise RuntimeError("PGRST125: Invalid path specified in request URL")

    repo = SupabaseRepository("https://abcdefghijklmnop.supabase.co", "anon-key")
    with pytest.raises(DatabaseError) as caught:
        repo._run(FailingBuilder(), what="schema probe users")
    message = str(caught.value)
    assert "PGRST125" in message
    assert "project root" in message
    assert "/rest/v1 endpoint" in message
