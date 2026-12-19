"""Which model Orpheus uses is whichever one datasette-llm says.

Local models are enabled at /-/llama-server and the model for each job is chosen
at /-/llm. Both jobs, reading documents (`orpheus`) and the chat (`agent`), may
use any model: a `llama-server/` one runs here, anything else is off-premise.
An off-premise model is only usable once Settings allows sending text off the
machine; reading also asks for consent on each document before a word is sent.

The local path below never follows that choice to a remote model: it picks from
the enabled llama-server models itself, so a call that is supposed to stay on
this machine cannot be redirected by a setting.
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

        local = self.model_id()
        if local is None:
            raise RuntimeError("No local model is enabled at /-/llama-server.")
        model = await LLM(self.datasette).model(local, purpose=PURPOSE)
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


def _setting(datasette, key: str, default: str) -> str:
    from orpheus.store import connect

    database = _database(datasette)
    if database is None or not database.path:
        return default
    try:
        store = connect(database.path, mode="read")
    except Exception:
        return default
    try:
        return store.setting(key, default)
    finally:
        store.close()


def _offsite_allowed(datasette) -> bool:
    from orpheus.store import connect

    database = _database(datasette)
    if database is None or not database.path:
        return False
    try:
        store = connect(database.path, mode="read")
    except Exception:
        return False
    try:
        return store.setting("cloud_ai_policy", "disabled") != "disabled"
    finally:
        store.close()


def chosen(datasette, purpose: str = PURPOSE) -> str | None:
    """The model picked for a job at /-/llm, if one was picked."""
    from datasette_llm.web_config import effective_config

    config = effective_config(datasette)
    # The job's own pick, else the default set at the top of the same page. Both
    # are a person's choice there; only a model nobody chose is "not set".
    return (((config.get("purposes") or {}).get(purpose) or {}).get("model")
            or config.get("default_model") or None)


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


SECRETS_TTL = 60.0


def cache_secret_list(ttl: float = SECRETS_TTL):
    """Stop datasette-secrets rebuilding its list of secret names on every lookup.

    Each lookup of one key rebuilds the whole list by asking datasette-llm to
    walk every installed model, about 10 ms with OpenRouter's few hundred. The
    Manage LLMs page looks up a key per model, twice, so it took five seconds.
    The list only changes when plugins or models are installed, which needs a
    restart, so a minute of reuse loses nothing. Returns what to call to undo it.
    """
    import time
    import datasette_secrets

    original = datasette_secrets.get_secrets
    if getattr(original, "_orpheus_cached", False):
        return lambda: None
    held: dict = {}

    async def cached(datasette):
        key = id(datasette)
        found = held.get(key)
        if found and time.monotonic() - found[0] < ttl:
            return list(found[1])
        value = await original(datasette)
        held[key] = (time.monotonic(), list(value))
        return value

    cached._orpheus_cached = True
    datasette_secrets.get_secrets = cached
    return lambda: setattr(datasette_secrets, "get_secrets", original)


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
            cache_secret_list()
        try:
            import datasette_llm  # noqa: F401
        except ImportError:
            return
        orpheus_llm.set_model_chooser(lambda purpose=PURPOSE: chosen(datasette, purpose))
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
    """The chat sees local models only, until Settings allows off-premise ones."""
    if purpose not in PURPOSES or _database(datasette) is None:
        return None
    if _setting(datasette, "ai_enabled", "on") == "off":
        return []                          # AI is off in Settings: no model for either job
    if purpose != "agent":
        return None
    if _offsite_allowed(datasette):
        return None
    return [model for model in models if model.model_id.startswith(PREFIX)]
