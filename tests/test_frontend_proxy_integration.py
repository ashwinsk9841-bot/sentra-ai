from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
BUILD_ID = FRONTEND / ".next" / "BUILD_ID"

pytestmark = pytest.mark.skipif(
    not BUILD_ID.is_file(), reason="run `npm run build` in frontend/ first"
)

STUB_CODE = r'''
import json, sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

class Handler(BaseHTTPRequestHandler):
    def _send(self, status, body, content_type):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        routes = {
            "/api/passthrough": (200, json.dumps({"ok": True, "data": {"value": 42}}), "application/json"),
            "/api/empty": (200, "", "text/plain"),
            "/api/badgateway": (502, "Bad Gateway", "text/plain"),
            "/api/malformed": (200, '{"ok":', "application/json"),
            "/api/upstreamerror": (503, json.dumps({"ok": False, "error": "upstream detail"}), "application/json"),
        }
        status, body, content_type = routes.get(path, (404, "not found", "text/plain"))
        self._send(status, body, content_type)

    def log_message(self, *args):
        pass

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[1])), Handler).serve_forever()
'''


def _free_ports(count: int) -> list[int]:
    sockets: list[socket.socket] = []
    ports: list[int] = []
    for _ in range(count):
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        sockets.append(sock)
        ports.append(int(sock.getsockname()[1]))
    for sock in sockets:
        sock.close()
    return ports


def _safe_env(**updates: str) -> dict[str, str]:
    env = os.environ.copy()
    for key in tuple(env):
        if any(
            token in key.upper()
            for token in ("KEY", "TOKEN", "SECRET", "PASSWORD", "CREDENTIAL")
        ):
            env.pop(key, None)
    env.update(updates)
    return env


def _spawn(command: list[str], cwd: Path, env: dict[str, str]) -> subprocess.Popen[bytes]:
    kwargs: dict[str, object] = {}
    if os.name == "posix":
        kwargs["start_new_session"] = True
    return subprocess.Popen(
        command,
        cwd=str(cwd),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        **kwargs,
    )


def _terminate(process: subprocess.Popen[bytes] | None) -> None:
    if process is None or process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/PID", str(process.pid), "/T", "/F"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        return
    try:
        os.killpg(os.getpgid(process.pid), 15)
        process.wait(timeout=10)
    except (ProcessLookupError, PermissionError, subprocess.TimeoutExpired):
        process.kill()


def _wait(url: str, process: subprocess.Popen[bytes] | None, timeout: float) -> None:
    deadline = time.time() + timeout
    last_error: Exception | None = None
    while time.time() < deadline:
        if process is not None and process.poll() is not None:
            raise RuntimeError(f"process exited with code {process.returncode} before {url}")
        try:
            with urllib.request.urlopen(url, timeout=2) as response:
                if response.status < 500:
                    return
        except (urllib.error.URLError, OSError, ValueError) as exc:
            last_error = exc
        time.sleep(0.25)
    raise RuntimeError(f"timed out waiting for {url}: {last_error}")


def _request(url: str) -> tuple[int, str, str]:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            return (
                int(response.status),
                str(response.headers.get("Content-Type") or ""),
                response.read().decode("utf-8", "replace"),
            )
    except urllib.error.HTTPError as exc:
        return (
            int(exc.code),
            str(exc.headers.get("Content-Type") or ""),
            exc.read().decode("utf-8", "replace"),
        )


def _start_next(port: int, backend_url: str, data_dir: str) -> subprocess.Popen[bytes]:
    npm = shutil.which("npm.cmd") or shutil.which("npm")
    if npm is None:
        raise RuntimeError("npm not found on PATH")
    env = _safe_env(
        NODE_ENV="production",
        PORT=str(port),
        SENTRA_API_URL=backend_url,
        SENTINEL_DATA_DIR=data_dir,
        SUPABASE_URL="https://your-project.supabase.co",
        SUPABASE_KEY="your-supabase-anon-key",
        SUPABASE_SERVICE_KEY="your-supabase-service-key",
    )
    process = _spawn(
        [npm, "run", "start", "--", "-H", "127.0.0.1", "-p", str(port)],
        FRONTEND,
        env,
    )
    _wait(f"http://127.0.0.1:{port}/", process, timeout=90)
    return process


@pytest.fixture(scope="module")
def real_stack():
    api_port, public_port = _free_ports(2)
    data_dir = tempfile.mkdtemp(prefix="sentra-proxy-integration-")
    env = _safe_env(
        NODE_ENV="production",
        PORT=str(public_port),
        SENTRA_API_PORT=str(api_port),
        SENTRA_API_URL=f"http://127.0.0.1:{api_port}",
        SENTINEL_DATA_DIR=data_dir,
        SUPABASE_URL="https://your-project.supabase.co",
        SUPABASE_KEY="your-supabase-anon-key",
        SUPABASE_SERVICE_KEY="your-supabase-service-key",
    )
    backend = _spawn(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "sentinel.api.server:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(api_port),
            "--no-access-log",
        ],
        ROOT,
        env,
    )
    frontend: subprocess.Popen[bytes] | None = None
    try:
        _wait(f"http://127.0.0.1:{api_port}/health", backend, timeout=90)
        frontend = _start_next(
            public_port, f"http://127.0.0.1:{api_port}", data_dir
        )
        yield f"http://127.0.0.1:{public_port}"
    finally:
        _terminate(frontend)
        _terminate(backend)
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.fixture(scope="module")
def stub_stack():
    stub_port, public_port = _free_ports(2)
    data_dir = tempfile.mkdtemp(prefix="sentra-proxy-stub-")
    stub = _spawn([sys.executable, "-c", STUB_CODE, str(stub_port)], ROOT, _safe_env())
    frontend: subprocess.Popen[bytes] | None = None
    try:
        _wait(f"http://127.0.0.1:{stub_port}/api/passthrough", stub, timeout=30)
        frontend = _start_next(
            public_port, f"http://127.0.0.1:{stub_port}", data_dir
        )
        yield f"http://127.0.0.1:{public_port}"
    finally:
        _terminate(frontend)
        _terminate(stub)
        shutil.rmtree(data_dir, ignore_errors=True)


@pytest.mark.parametrize(
    ("path", "key"),
    [
        ("/health", "status"),
        ("/api/live", "status"),
        ("/api/ready", "healthy"),
        ("/api/dashboard?window=1h", "window"),
        ("/api/health", "health"),
        ("/api/series?window=1h", "ts"),
    ],
)
def test_public_routes_reach_backend(real_stack: str, path: str, key: str) -> None:
    status, content_type, text = _request(real_stack + path)
    assert status == 200, text
    assert "json" in content_type.lower()
    payload = json.loads(text)
    assert payload["ok"] is True
    assert key in payload["data"]


def test_proxy_forwards_valid_backend_json(stub_stack: str) -> None:
    status, _, text = _request(stub_stack + "/api/passthrough")
    assert status == 200
    assert json.loads(text) == {"ok": True, "data": {"value": 42}}


def test_proxy_wraps_empty_backend_response(stub_stack: str) -> None:
    status, _, text = _request(stub_stack + "/api/empty")
    assert status == 200
    payload = json.loads(text)
    assert payload["ok"] is False
    assert "empty response" in payload["error"]
    assert payload["error_id"]


def test_proxy_preserves_bad_gateway_status_with_json(stub_stack: str) -> None:
    status, _, text = _request(stub_stack + "/api/badgateway")
    assert status == 502
    payload = json.loads(text)
    assert payload["ok"] is False
    assert "non-JSON response (HTTP 502)" in payload["error"]
    assert payload["error_id"]


def test_proxy_wraps_malformed_backend_json(stub_stack: str) -> None:
    status, _, text = _request(stub_stack + "/api/malformed")
    assert status == 200
    payload = json.loads(text)
    assert payload["ok"] is False
    assert "malformed JSON" in payload["error"]


def test_proxy_preserves_backend_error_payload(stub_stack: str) -> None:
    status, _, text = _request(stub_stack + "/api/upstreamerror")
    assert status == 503
    assert json.loads(text) == {"ok": False, "error": "upstream detail"}


def test_client_bundle_has_no_backend_host() -> None:
    chunks = sorted((FRONTEND / ".next" / "static").rglob("*.js"))
    assert chunks
    forbidden = ("127.0.0.1:8000", "127.0.0.1:8787", "SENTRA_API_URL")
    for chunk in chunks:
        text = chunk.read_text(encoding="utf-8", errors="ignore")
        for token in forbidden:
            assert token not in text, f"{token} found in {chunk.name}"
