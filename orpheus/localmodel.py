"""The local model, as the core sees it: something that answers a prompt.

The core does not choose or reach a model. Under Datasette,
`plugins/orpheus_models.py` installs a backend that asks datasette-llm. Anywhere
else there is none, and extraction is by rules.

A backend has `model_id()`, returning the model it would use or None, and
`ask(system, text)`, returning the reply. Both are called off the event loop.
"""

from __future__ import annotations

from .utils import OrpheusError

_backends: dict[str, object] = {}


def _key(store) -> str:
    return str(getattr(store, "path", None))


def install(path, backend) -> None:
    _backends[str(path)] = backend


def model_id(store) -> str | None:
    backend = _backends.get(_key(store))
    return backend.model_id() if backend else None


def ask(store, system: str, text: str) -> str:
    backend = _backends.get(_key(store))
    if backend is None:
        raise OrpheusError("AI on a local model needs Orpheus served by Datasette.")
    reply = backend.ask(system, text)
    if not (reply or "").strip():
        # Otherwise it parses as "read the document and found nothing".
        raise OrpheusError("The model returned an empty reply.")
    return reply
