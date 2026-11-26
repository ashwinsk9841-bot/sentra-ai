from __future__ import annotations

import pytest

from sentinel.database.supabase import SupabaseRepository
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
    assert "PGRST205" in message
    assert "devices" in message
