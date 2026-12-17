"""Run llama.cpp on a model file already on this computer.

Modelled on taxfold's `internal/llm/llamacpp.go`. Nothing is downloaded. One
server at a time, on loopback, on a free port, behind a key generated here; it
is started on first use and stopped once it has been idle for a while.
"""

from __future__ import annotations

import atexit
import ctypes
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .utils import OrpheusError

IDLE_SECONDS = 600
READY_SECONDS = 180

_SPLIT = re.compile(r"^(.*)-(\d{5})-of-(\d{5})$")


def roots() -> list[Path]:
    home = Path.home()
    return [home / ".cache" / "llama.cpp", home / ".cache" / "huggingface" / "hub",
            home / ".lmstudio" / "models", home / "models"]


def find_binary() -> str | None:
    local = Path.home() / ".local" / "bin" / "llama-server"
    return shutil.which("llama-server") or (str(local) if local.is_file() else None)


def find_models(search: list[Path] | None = None) -> dict[str, str]:
    """Chat-capable GGUF files on this computer, as `{name: path}`."""
    found: dict[str, str] = {}
    for root in search if search is not None else roots():
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.gguf")):
            name = path.stem
            lower = name.lower()
            # Projectors and vocab files are not models; `decision/` holds
            # models that answer multiple choice and cannot generate text.
            if "mmproj" in lower or "embed" in lower or lower.startswith("ggml-vocab") \
                    or "decision" in path.relative_to(root).parts or not path.is_file():
                continue
            split = _SPLIT.match(name)
            if split:
                base, part, total = split.group(1), split.group(2), int(split.group(3))
                shards = [path.with_name(f"{base}-{n:05d}-of-{total:05d}.gguf")
                          for n in range(1, total + 1)]
                # Listed once, and only when every part has finished downloading.
                if int(part) != 1 or not all(s.is_file() for s in shards):
                    continue
                name = base
            found.setdefault(name, str(path))
    return found


# On Linux the child is told to die with us, however we are stopped. The signal
# follows the *thread* that started it, so one long-lived thread starts them all.
_spawner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="llama-spawn")


def _die_with_parent() -> None:
    ctypes.CDLL(None).prctl(1, 15)  # PR_SET_PDEATHSIG, SIGTERM


def _spawn(*args, **kwargs) -> subprocess.Popen:
    if sys.platform == "linux":
        kwargs["preexec_fn"] = _die_with_parent
    return _spawner.submit(subprocess.Popen, *args, **kwargs).result()


class _Server:
    def __init__(self, binary: str, name: str, path: str, cpu: bool):
        self.name, self.cpu = name, cpu
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}/v1"
        self.key = secrets.token_urlsafe(24)
        self.log = tempfile.TemporaryFile()
        # The key goes in the environment: arguments are readable by other programs.
        self.process = _spawn(
            [binary, "-m", path, "--host", "127.0.0.1", "--port", str(port),
             "-c", "32768", "--parallel", "1", "--jinja",
             *(["--device", "none"] if cpu else [])],
            env={**os.environ, "LLAMA_API_KEY": self.key},
            stdout=self.log, stderr=subprocess.STDOUT)
        deadline = time.monotonic() + READY_SECONDS
        while True:
            if self.process.poll() is not None:
                raise OrpheusError(f"llama.cpp could not load {name}: {self._last_error()}")
            if time.monotonic() > deadline:
                self.stop()
                raise OrpheusError(f"llama.cpp did not load {name} within {READY_SECONDS}s.")
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/health", timeout=2)
                return
            except OSError:
                time.sleep(0.3)

    def _last_error(self) -> str:
        self.log.seek(0)
        lines = self.log.read().decode(errors="replace").strip().splitlines()
        errors = [line for line in lines if " E " in line] or lines
        return (errors[0] if errors else "it exited without saying why")[:300]

    def stop(self) -> None:
        if self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.process.kill()


_lock = threading.Lock()
_server: _Server | None = None
_timer: threading.Timer | None = None


def stop() -> None:
    global _server
    server, _server = _server, None
    if server:
        server.stop()


def _stop_if_idle() -> None:
    with _lock:
        stop()


#: Whether each attempt is CPU-only. After a crash it goes straight to the CPU:
#: the usual cause is the GPU, and retrying there can reset it under whatever
#: else is using it.
ATTEMPTS = (False, True)


def run(name: str, send):
    """Call `send(base_url, api_key)` against `name`, surviving a llama.cpp crash.

    Only a crash is retried. An error from a server that is still running is
    the answer, and asking again would not change it.
    """
    for attempt, cpu in enumerate(ATTEMPTS):
        base_url, key = ensure(name, cpu)
        server = _server
        try:
            return send(base_url, key)
        except Exception:
            if attempt == len(ATTEMPTS) - 1 or not _died(server):
                raise


def _died(server) -> bool:
    if server is None:
        return False
    try:
        server.process.wait(timeout=15)
        return True
    except subprocess.TimeoutExpired:
        return False


def ensure(name: str, cpu: bool = False) -> tuple[str, str]:
    """`(base_url, api_key)` for a server running `name`, starting one if needed."""
    global _server, _timer
    with _lock:
        if _timer:
            _timer.cancel()
        if _server is None or (_server.name, _server.cpu) != (name, cpu) \
                or _server.process.poll() is not None:
            stop()
            binary = find_binary()
            if not binary:
                raise OrpheusError("llama-server was not found on this computer.")
            path = find_models().get(name)
            if not path:
                raise OrpheusError(f"The model {name!r} is not on this computer. "
                                   "Choose another in Settings.")
            _server = _Server(binary, name, path, cpu)
        # Longer than a request can take, so it cannot fire in the middle of one.
        _timer = threading.Timer(IDLE_SECONDS, _stop_if_idle)
        _timer.daemon = True
        _timer.start()
        return _server.base_url, _server.key


atexit.register(stop)
