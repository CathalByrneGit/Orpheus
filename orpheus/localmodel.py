"""Local models, served by `datasette-llama-server`.

That plugin owns the llama.cpp process: finding it, starting it on first use,
loading and unloading models, stopping it when idle. This is only the way
Orpheus borrows it, so extraction and the chat share one server and one copy
of the model.

It exists inside a running Datasette. A script or the CLI has no manager, and
uses a server address instead.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
from contextlib import contextmanager
from typing import Iterator

from .utils import OrpheusError

# A little over the plugin's own two-minute startup timeout.
START_SECONDS = 150


def _manager():
    try:
        from datasette_llama_server.manager import get_manager
    except ImportError:
        return None
    return get_manager()


def models() -> list[str]:
    """Models enabled on the `/-/llama-server` page."""
    manager = _manager()
    if manager is None:
        return []
    return sorted(record.router_model_id for record in manager.llm_models())


def connection(name: str) -> tuple[str, str | None]:
    """`(base_url, api_key)` for `name`, starting llama.cpp if it is not running.

    Blocks, so call it from a worker thread and never on Datasette's event loop:
    it is that loop which does the starting.
    """
    manager = _manager()
    if manager is None:
        raise OrpheusError(
            "Local models are run by datasette-llama-server, which is not running "
            "here. Serve with Datasette, or set a model server address in Settings.")
    if name not in models():
        raise OrpheusError(
            f"The model {name!r} is not enabled. Enable it at /-/llama-server, "
            "or choose another in Settings.")
    found = manager.current_connection()
    if found is None:
        loop = manager.loop
        if loop is None or not loop.is_running():
            raise OrpheusError("llama.cpp is not running and cannot be started from here.")
        future = asyncio.run_coroutine_threadsafe(manager.connection(), loop)
        try:
            found = future.result(timeout=START_SECONDS)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise OrpheusError("Timed out waiting for llama.cpp to start.") from exc
        except Exception as exc:  # noqa: BLE001 - its errors are written for a user
            raise OrpheusError(str(exc)) from exc
    return found.api_base, found.api_key


@contextmanager
def in_use(name: str) -> Iterator[None]:
    """Mark a request as running, so the server is not stopped as idle under it."""
    manager = _manager()
    if manager is None:
        yield
        return
    manager.prompt_started(name)
    try:
        yield
    finally:
        manager.prompt_finished(name)
