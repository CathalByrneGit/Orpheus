"""Orpheus's local model is whichever one datasette-llm says.

Models are enabled at /-/llama-server and chosen per job at /-/llm. Both jobs
here, reading documents and the chat, are held to llama-server models: no page
text should leave because somebody had an API key in their environment.
"""

from __future__ import annotations

import asyncio
import concurrent.futures

from datasette import hookimpl

from orpheus import llm as orpheus_llm
from orpheus import localmodel

PURPOSE = "orpheus"
PURPOSES = (PURPOSE, "agent")
PREFIX = "llama-server/"
TIMEOUT = 480


def _database(datasette):
    config = datasette.plugin_config("orpheus-datasette") or {}
    try:
        return datasette.get_database(config.get("database", "orpheus"))
    except KeyError:
        return None


def _enabled() -> list[str]:
    try:
        from datasette_llama_server.manager import get_manager
    except ImportError:
        return []
    manager = get_manager()
    if manager is None:
        return []
    return sorted(record.llm_model_id for record in manager.llm_models())


def pick(datasette, purpose: str) -> str | None:
    """The model set for this job at /-/llm, if it is usable; else the first enabled."""
    enabled = _enabled()
    if not enabled:
        return None
    from datasette_llm.web_config import effective_config

    config = effective_config(datasette)
    for chosen in (((config.get("purposes") or {}).get(purpose) or {}).get("model"),
                   config.get("default_model")):
        if chosen in enabled:
            return chosen
    return enabled[0]


class Backend:
    def __init__(self, datasette, loop):
        self.datasette, self.loop = datasette, loop

    def model_id(self):
        return pick(self.datasette, PURPOSE)

    async def _ask(self, system, text):
        from datasette_llm import LLM

        model = await LLM(self.datasette).model(purpose=PURPOSE)
        response = await model.prompt(text, system=system, temperature=0,
                                      stream=False)
        return await response.text()

    def ask(self, system, text):
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            raise RuntimeError("Model calls must run off the event loop.")
        future = asyncio.run_coroutine_threadsafe(self._ask(system, text), self.loop)
        try:
            return future.result(timeout=TIMEOUT)
        except concurrent.futures.TimeoutError:
            future.cancel()
            raise


class SecretKeys:
    """Keys entered on /-/secrets, for the cloud calls Orpheus makes itself.

    The cloud engines call `llm` directly so that the policy, the opt-in and the
    audit row cannot be skipped, which also means Datasette's key store was never
    consulted. This gives them the key and nothing else; the gate has already
    run by the time anything asks.
    """

    TIMEOUT = 10

    def __init__(self, datasette, loop):
        self.datasette, self.loop = datasette, loop

    def __call__(self, name: str) -> str | None:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            # On the event loop itself, waiting would wait for ourselves.
            return None
        from datasette_secrets import get_secret

        future = asyncio.run_coroutine_threadsafe(
            get_secret(self.datasette, name), self.loop)
        try:
            return future.result(timeout=self.TIMEOUT)
        except concurrent.futures.TimeoutError:
            future.cancel()
            return None


@hookimpl
def startup(datasette):
    async def inner():
        database = _database(datasette)
        if database is None or not database.path:
            return
        loop = asyncio.get_running_loop()
        try:
            import datasette_secrets  # noqa: F401
        except ImportError:
            pass
        else:
            orpheus_llm.set_key_provider(SecretKeys(datasette, loop))
        try:
            import datasette_llm  # noqa: F401
        except ImportError:
            return
        localmodel.install(database.path, Backend(datasette, loop))

    return inner


@hookimpl(optionalhook=True)
def register_llm_purposes(datasette):
    from datasette_llm import Purpose

    return [Purpose(name=PURPOSE,
                    description="Orpheus: classifying and extracting from documents")]


@hookimpl(optionalhook=True)
def llm_default_model(datasette, purpose):
    if purpose not in PURPOSES or _database(datasette) is None:
        return None
    return pick(datasette, purpose)


@hookimpl(optionalhook=True)
def llm_filter_models(datasette, models, purpose):
    if purpose not in PURPOSES or _database(datasette) is None:
        return None
    return [model for model in models if model.model_id.startswith(PREFIX)]
