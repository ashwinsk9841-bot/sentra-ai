#!/usr/bin/env python
"""Container entrypoint: run the whole SENTRA AI stack as one process tree.

Responsibilities
----------------
1. Start FastAPI on an INTERNAL port bound to loopback only.
2. Wait until ``/health`` answers before starting Next.js, so the first visitor
   never sees a 502 from the API proxy.
3. Start Next.js bound to ``$PORT`` - the single public port Render assigns.
4. Export ``SENTRA_API_URL`` for the Next.js server only, so its existing
   ``/api/*`` route handler can reach the backend server-side.
5. Forward SIGTERM/SIGINT and tear the whole tree down, so the container stops
   promptly and Render does not have to SIGKILL it.
6. Exit non-zero if either process dies, so a crashed service is not reported
   as healthy.

The browser only ever calls same-origin ``/api/*`` on the public URL. No
hostname, port or secret is ever sent to the client, and no browser-side
request is made to localhost.
"""

from __future__ import annotations

import os
import shutil
import signal
import stat
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

APP = Path(__file__).resolve().parent.parent
FRONTEND = APP / "frontend"

# Render injects PORT. 3000 is only a local-container fallback and is never
# baked into an image or a browser request.
PUBLIC_PORT = int(os.environ.get("PORT") or 3000)
API_PORT = int(os.environ.get("SENTRA_API_PORT") or 8000)
BIND = "0.0.0.0"
API_BIND = "127.0.0.1"
API_URL = f"http://{API_BIND}:{API_PORT}"
STARTUP_TIMEOUT_S = 300
DATA_DIR_ENV = "SENTINEL_DATA_DIR"
FALLBACK_DATA_DIR = APP / "data"
DATA_MARKERS = ("sentinel_local.db", "vectors", "uploads", "models")

_COLOR = sys.stdout.isatty() and not os.environ.get("NO_COLOR")


def _paint(text: str, code: str) -> str:
    return f"\033[{code}m{text}\033[0m" if _COLOR else text


def info(message: str) -> None:
    print(_paint(f"[sentra] {message}", "36"), flush=True)


def ok(message: str) -> None:
    print(_paint(f"[sentra] {message}", "32"), flush=True)


def warn(message: str) -> None:
    print(_paint(f"[sentra] {message}", "33"), flush=True)


def fail(message: str) -> None:
    print(_paint(f"[sentra] ERROR: {message}", "31"), file=sys.stderr, flush=True)


def _runtime_identity() -> tuple[int, int, str] | None:
    if os.name != "posix":
        return None
    try:
        import pwd

        user = pwd.getpwnam("sentra")
    except (ImportError, KeyError):
        return None
    return user.pw_uid, user.pw_gid, user.pw_dir


def _is_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        return True
    except OSError:
        return False


def _has_existing_data(path: Path) -> bool:
    try:
        if any((path / marker).exists() for marker in DATA_MARKERS):
            return True
        return any(item.name != ".write_test" for item in path.iterdir())
    except OSError:
        return False


def _chown_tree(path: Path, uid: int, gid: int) -> None:
    mode = path.stat().st_mode
    os.chown(path, uid, gid)
    os.chmod(path, mode | stat.S_IRWXU)
    for current, dirs, files in os.walk(path):
        for name in dirs:
            target = Path(current) / name
            try:
                target_mode = target.stat().st_mode
                os.chown(target, uid, gid, follow_symlinks=False)
                os.chmod(target, target_mode | stat.S_IRWXU)
            except OSError:
                continue
        for name in files:
            target = Path(current) / name
            try:
                target_mode = target.stat().st_mode
                os.chown(target, uid, gid, follow_symlinks=False)
                os.chmod(target, target_mode | stat.S_IRUSR | stat.S_IWUSR)
            except OSError:
                continue


def prepare_data_dir() -> Path:
    configured = Path(os.environ.get(DATA_DIR_ENV) or FALLBACK_DATA_DIR).expanduser()
    identity = _runtime_identity()
    if os.name == "posix" and os.geteuid() == 0 and identity is not None:
        uid, gid, _ = identity
        try:
            configured.mkdir(parents=True, exist_ok=True)
            _chown_tree(configured, uid, gid)
        except OSError as exc:
            warn(f"could not prepare data directory {configured}: {exc}")
    if _is_writable(configured):
        os.environ[DATA_DIR_ENV] = str(configured)
        return configured
    if _has_existing_data(configured):
        fail(
            f"data directory {configured} is not writable and already contains data; "
            "fix its ownership and retry instead of falling back"
        )
        raise SystemExit(1)
    if not _is_writable(FALLBACK_DATA_DIR):
        fail(f"fallback data directory {FALLBACK_DATA_DIR} is not writable")
        raise SystemExit(1)
    warn(
        f"data directory {configured} is not writable and contains no existing data; "
        f"using {FALLBACK_DATA_DIR} (not persistent across deploys)"
    )
    os.environ[DATA_DIR_ENV] = str(FALLBACK_DATA_DIR)
    return FALLBACK_DATA_DIR


def drop_privileges() -> None:
    if os.name != "posix" or os.geteuid() != 0:
        return
    identity = _runtime_identity()
    if identity is None:
        warn("sentra runtime user not found; continuing with current privileges")
        return
    uid, gid, home = identity
    try:
        if hasattr(os, "setgroups"):
            os.setgroups([])
        os.setgid(gid)
        os.setuid(uid)
        os.environ["HOME"] = home
    except OSError as exc:
        fail(f"could not drop runtime privileges: {exc}")
        raise SystemExit(1)


def npm_exe() -> str:
    exe = shutil.which("npm") or shutil.which("npm.cmd")
    if exe is None:
        fail("npm not found on PATH; the runtime image must include Node.js")
        raise SystemExit(1)
    return exe


def wait_for_health(
    url: str, timeout: float, process: subprocess.Popen[bytes] | None = None
) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if process is not None and process.poll() is not None:
            return False
        try:
            with urllib.request.urlopen(url, timeout=5) as response:
                if response.status == 200:
                    return True
        except (urllib.error.URLError, OSError, ValueError):
            time.sleep(1.5)
    return False


class Supervisor:
    """Starts both processes and keeps them alive as one unit."""

    def __init__(self) -> None:
        self._children: list[subprocess.Popen[bytes]] = []
        self._labels: dict[int, str] = {}
        self._stopping = False

    def spawn(self, label: str, command: list[str], *, cwd: Path, env: dict[str, str]) -> subprocess.Popen[bytes]:
        info(f"starting {label}: {' '.join(command)}")
        kwargs: dict[str, object] = {}
        if os.name == "posix":
            # Own process group, so one signal reaps the whole subtree
            # (npm -> next -> node).
            kwargs["start_new_session"] = True
        try:
            process = subprocess.Popen(command, cwd=str(cwd), env=env, **kwargs)
        except OSError as exc:
            fail(f"could not start {label}: {exc}")
            raise SystemExit(1) from exc
        self._children.append(process)
        self._labels[process.pid] = label
        return process

    def alive(self) -> list[subprocess.Popen[bytes]]:
        return [child for child in self._children if child.poll() is None]

    def request_stop(self, *_args: object) -> None:
        """SIGTERM/SIGINT lands here; start the ordered shutdown once."""
        if self._stopping:
            return
        self._stopping = True
        print(flush=True)
        info("shutdown requested, stopping both processes")
        for child in reversed(self.alive()):
            self._terminate_tree(child)

    def stop(self) -> None:
        self.request_stop()
        deadline = time.time() + 20
        while self.alive() and time.time() < deadline:
            time.sleep(0.2)
        for child in self.alive():
            self._terminate_tree(child)

    @staticmethod
    def _terminate_tree(process: subprocess.Popen[bytes]) -> None:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            process.terminate()
        try:
            process.wait(timeout=15)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            except OSError:
                process.kill()


def main() -> int:
    if sys.version_info < (3, 10):
        fail("Python 3.10+ is required")
        return 1

    build_id = FRONTEND / ".next" / "BUILD_ID"
    if not build_id.is_file():
        fail("no Next.js production build found at frontend/.next/BUILD_ID")
        warn("run `npm run build` in frontend/ before starting the container")
        return 1

    supervisor = Supervisor()
    signal.signal(signal.SIGTERM, supervisor.request_stop)
    signal.signal(signal.SIGINT, supervisor.request_stop)

    try:
        data_dir = prepare_data_dir()
        drop_privileges()

        frontend_env = dict(os.environ)
        frontend_env["SENTRA_API_URL"] = API_URL
        frontend_env["NODE_ENV"] = "production"
        frontend_env.pop("PORT", None)

        info(f"data directory: {data_dir}")
        info(f"public port: {PUBLIC_PORT} (this is the only published port)")
        info(f"internal API port: {API_PORT} ({API_BIND}, loopback only)")

        backend = supervisor.spawn(
            "backend",
            [
                sys.executable, "-m", "uvicorn", "sentinel.api.server:app",
                "--host", API_BIND, "--port", str(API_PORT),
                "--timeout-keep-alive", "65",
                "--no-access-log",
            ],
            cwd=APP,
            env=dict(os.environ),
        )

        if not wait_for_health(f"{API_URL}/health", timeout=STARTUP_TIMEOUT_S, process=backend):
            fail(f"backend did not answer /health on {API_URL} within {STARTUP_TIMEOUT_S}s")
            if backend.poll() is not None:
                fail(f"backend exited early with code {backend.returncode}")
            return 1
        ok(f"backend healthy on {API_BIND}:{API_PORT} (internal)")

        supervisor.spawn(
            "frontend",
            [npm_exe(), "run", "start", "--", "-H", BIND, "-p", str(PUBLIC_PORT)],
            cwd=FRONTEND,
            env=frontend_env,
        )

        print(flush=True)
        ok(f"SENTRA AI is live on port {PUBLIC_PORT}")
        info("  /       -> Next.js (all UI pages)")
        info("  /api/*  -> FastAPI via the in-app proxy (no second public port)")
        print(flush=True)

        exit_code = 0
        while True:
            time.sleep(1.0)
            if supervisor._stopping:
                break
            for child in list(supervisor._children):
                code = child.poll()
                if code is None:
                    continue
                label = supervisor._labels.get(child.pid, "process")
                fail(f"{label} exited with code {code}")
                exit_code = code or 1
                supervisor.stop()
                break
            if exit_code != 0 and not supervisor.alive():
                break
            if supervisor._stopping and not supervisor.alive():
                break
        return exit_code
    except KeyboardInterrupt:
        supervisor.request_stop()
        return 0
    finally:
        supervisor.stop()
        ok("stopped")


if __name__ == "__main__":
    sys.exit(main())
