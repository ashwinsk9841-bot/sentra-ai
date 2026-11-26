from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from sentinel.api import server as server_module
from sentinel.api.server import create_app

REPO = Path(__file__).resolve().parent.parent
docker_start = importlib.import_module("scripts.docker_start")


def test_lifespan_does_not_initialize_services(monkeypatch: pytest.MonkeyPatch) -> None:
    def explode() -> Any:
        raise AssertionError("startup must not depend on the service graph")

    monkeypatch.setattr(server_module, "services", explode)
    with TestClient(create_app()) as client:
        assert client.get("/health").status_code == 200


def test_health_is_immediate_liveness_without_dependencies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def explode(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("liveness must not consult dependencies")

    monkeypatch.setattr(server_module, "services", explode)
    monkeypatch.setattr(server_module, "get_health", explode)
    response = TestClient(create_app()).get("/health")
    assert response.status_code == 200
    assert response.json() == {"ok": True, "status": "live"}


def test_prepare_data_dir_uses_configured_writable_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "data"
    monkeypatch.setenv(docker_start.DATA_DIR_ENV, str(target))
    assert docker_start.prepare_data_dir() == target
    assert docker_start.os.environ[docker_start.DATA_DIR_ENV] == str(target)


def test_prepare_data_dir_falls_back_only_when_no_data_exists(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    configured = tmp_path / "mount"
    fallback = tmp_path / "fallback"
    monkeypatch.setenv(docker_start.DATA_DIR_ENV, str(configured))
    monkeypatch.setattr(docker_start, "FALLBACK_DATA_DIR", fallback)
    monkeypatch.setattr(docker_start, "_is_writable", lambda path: path == fallback)
    monkeypatch.setattr(docker_start, "_has_existing_data", lambda path: False)
    assert docker_start.prepare_data_dir() == fallback
    assert docker_start.os.environ[docker_start.DATA_DIR_ENV] == str(fallback)


def test_prepare_data_dir_refuses_to_abandon_existing_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    configured = tmp_path / "mount"
    monkeypatch.setenv(docker_start.DATA_DIR_ENV, str(configured))
    monkeypatch.setattr(docker_start, "_is_writable", lambda path: False)
    monkeypatch.setattr(docker_start, "_has_existing_data", lambda path: True)
    with pytest.raises(SystemExit) as caught:
        docker_start.prepare_data_dir()
    assert caught.value.code == 1
    assert "already contains data" in capsys.readouterr().err


def test_production_launch_contract_is_preserved() -> None:
    source = (REPO / "scripts" / "docker_start.py").read_text(encoding="utf-8")
    assert 'API_BIND = "127.0.0.1"' in source
    assert '"--host", API_BIND' in source
    assert '"--port", str(API_PORT)' in source
    assert 'wait_for_health(f"{API_URL}/health"' in source
    assert "prepare_data_dir()" in source
    assert "drop_privileges()" in source


def test_container_can_prepare_persistent_disk() -> None:
    dockerfile = (REPO / "Dockerfile").read_text(encoding="utf-8")
    render = (REPO / "render.yaml").read_text(encoding="utf-8")
    assert "USER root" in dockerfile
    assert "/var/data" in dockerfile
    assert "mountPath: /var/data" in render
    assert "value: /var/data" in render
    assert "healthCheckPath: /api/live" in render
    assert "healthCheckPath: /api/ready" not in render
