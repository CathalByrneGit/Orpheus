"""A key stored in Datasette's secrets can serve Orpheus's own cloud calls.

What has to hold: the stored key is used and the policy gate is not weakened by
its existence; an explicit key still overrides it; a broken secret store reads as
"no key" rather than a traceback; the key never reaches the audit log; and
waiting for the secret from the event loop thread cannot deadlock it.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from orpheus import llm
from orpheus.ingest import ingest
from orpheus.population import populate
from orpheus.utils import OrpheusError


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    previous = llm.set_key_provider(None)
    for name in ("ORPHEUS_CLOUD_API_KEY", "OPENROUTER_API_KEY", "GEMINI_API_KEY",
                 "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "LANGEXTRACT_API_KEY",
                 "ORPHEUS_CLOUD_PROVIDER"):
        monkeypatch.delenv(name, raising=False)
    yield
    llm.set_key_provider(previous)


def _provider(secrets: dict, asked: list | None = None):
    def fn(name):
        if asked is not None:
            asked.append(name)
        return secrets.get(name)
    return fn


# -- the hook ---------------------------------------------------------------

def test_a_provider_name_becomes_the_secret_name():
    asked: list = []
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "sk-or-1"}, asked))
    assert llm.provider_key("openrouter") == "sk-or-1"
    assert asked == ["OPENROUTER_API_KEY"]
    assert llm.provider_key("gemini") is None


def test_with_no_provider_installed_nothing_is_found():
    assert llm.provider_key("openrouter") is None
    assert llm.provider_key(None) is None
    assert llm.provider_key("") is None


def test_a_secret_store_that_raises_reads_as_no_key():
    def broken(name):
        raise RuntimeError("database is locked: /secret/path")
    llm.set_key_provider(broken)
    assert llm.provider_key("openrouter") is None


def test_an_empty_secret_is_not_a_key():
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": ""}))
    assert llm.provider_key("openrouter") is None


def test_a_models_own_provider_key_beats_a_generic_one():
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "stored"}))
    model = SimpleNamespace(needs_key="openrouter")
    assert llm.model_key(model, "generic") == "stored"
    assert llm.model_key(SimpleNamespace(needs_key="gemini"), "generic") == "generic"
    assert llm.model_key(SimpleNamespace(needs_key=None), None) is None


# -- model_config -----------------------------------------------------------

def test_the_stored_key_is_used_for_the_cloud_tier(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "stored"}))
    config = llm.model_config(None, "cloud")
    assert config["provider"] == "openrouter" and config["api_key"] == "stored"


def test_an_explicit_orpheus_key_still_overrides_it(monkeypatch):
    monkeypatch.setenv("ORPHEUS_CLOUD_API_KEY", "explicit")
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "stored"}))
    assert llm.model_config(None, "cloud")["api_key"] == "explicit"


def test_the_environment_serves_when_nothing_is_stored(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "from-env")
    llm.set_key_provider(_provider({}))
    assert llm.model_config(None, "cloud")["api_key"] == "from-env"


def test_the_local_tier_never_asks_for_a_key():
    asked: list = []
    llm.set_key_provider(_provider({"OLLAMA_API_KEY": "x", "LOCAL_API_KEY": "x"}, asked))
    assert llm.model_config(None, "local")["api_key"] is None
    assert asked == []


# -- end to end through the gate -------------------------------------------

class _Capture(BaseHTTPRequestHandler):
    seen: dict = {}

    def do_POST(self):
        self.rfile.read(int(self.headers["Content-Length"]))
        _Capture.seen = {"authorization": self.headers.get("Authorization")}
        body = json.dumps({"choices": [{"message": {"content": '{"extractions": []}'}}]}).encode()
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture
def served(store, tmp_path):
    server = HTTPServer(("127.0.0.1", 0), _Capture)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    store.insert("actors", {"actor_id": "act_t", "display_name": "T", "is_admin": 1,
                            "created_at": "2026-01-01T00:00:00Z"})
    path = tmp_path / "a.txt"
    path.write_text("Ardmore Digital Limited signed on 4 February 2026.")
    document_id = ingest(store, path, actor_id="act_t", storage_root=tmp_path / "s")["document_id"]
    store.set_setting("extraction_engine", "chat")
    store.set_setting("cloud_base_url", f"http://127.0.0.1:{server.server_port}/v1")
    _Capture.seen = {}
    yield store, document_id
    server.shutdown()


def test_a_cloud_call_carries_the_stored_key(served, monkeypatch):
    store, document_id = served
    store.set_setting("cloud_ai_policy", "per_user")
    monkeypatch.setenv("ORPHEUS_CLOUD_PROVIDER", "openrouter")
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "sk-stored"}))
    populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert _Capture.seen["authorization"] == "Bearer sk-stored"


def test_the_key_is_not_written_to_the_audit_log(served, monkeypatch):
    store, document_id = served
    store.set_setting("cloud_ai_policy", "per_user")
    monkeypatch.setenv("ORPHEUS_CLOUD_PROVIDER", "openrouter")
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "sk-stored-SECRET"}))
    populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    rows = store.query("SELECT * FROM llm_calls")
    assert rows and "sk-stored-SECRET" not in json.dumps([dict(r) for r in rows], default=str)


def test_a_stored_key_does_not_open_the_gate(served, monkeypatch):
    store, document_id = served            # policy left at its default: disabled
    asked: list = []
    monkeypatch.setenv("ORPHEUS_CLOUD_PROVIDER", "openrouter")
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "sk-stored"}, asked))
    with pytest.raises(OrpheusError, match="Cloud processing is disabled"):
        populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert asked == [] and _Capture.seen == {}


def test_a_stored_key_does_not_replace_the_per_run_opt_in(served, monkeypatch):
    store, document_id = served
    store.set_setting("cloud_ai_policy", "per_user")
    asked: list = []
    llm.set_key_provider(_provider({"OPENROUTER_API_KEY": "sk-stored"}, asked))
    with pytest.raises(OrpheusError):
        populate(store, document_id, tier="cloud", opt_in=False, actor_id="act_t")
    assert asked == [] and _Capture.seen == {}


# -- the Datasette side -----------------------------------------------------

def _plugin():
    path = Path(__file__).resolve().parents[1] / "plugins" / "orpheus_models.py"
    spec = importlib.util.spec_from_file_location("orpheus_models_keys_test", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def fake_secrets(monkeypatch):
    calls: list = []

    async def get_secret(datasette, name, actor_id=None):
        calls.append(name)
        return {"OPENROUTER_API_KEY": "sk-from-datasette"}.get(name)

    module = SimpleNamespace(get_secret=get_secret)
    monkeypatch.setitem(sys.modules, "datasette_secrets", module)
    return calls


def test_a_worker_thread_reads_the_secret_through_the_event_loop(fake_secrets):
    plugin = _plugin()
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    try:
        keys = plugin.SecretKeys(object(), loop)
        assert keys("OPENROUTER_API_KEY") == "sk-from-datasette"
        assert keys("GEMINI_API_KEY") is None
        assert fake_secrets == ["OPENROUTER_API_KEY", "GEMINI_API_KEY"]
    finally:
        loop.call_soon_threadsafe(loop.stop)


def test_asking_from_the_event_loop_gives_up_rather_than_deadlock(fake_secrets):
    plugin = _plugin()

    import time

    async def main():
        keys = plugin.SecretKeys(object(), asyncio.get_running_loop())
        keys.TIMEOUT = 5          # a blocked loop would sit out all of this
        started = time.monotonic()
        return keys("OPENROUTER_API_KEY"), time.monotonic() - started

    key, waited = asyncio.run(main())
    assert key is None and waited < 1
    assert fake_secrets == []


def test_a_secret_lookup_that_never_answers_times_out_as_no_key(monkeypatch):
    async def get_secret(*a, **k):
        await asyncio.sleep(60)

    monkeypatch.setitem(sys.modules, "datasette_secrets", SimpleNamespace(get_secret=get_secret))
    plugin = _plugin()
    loop = asyncio.new_event_loop()
    threading.Thread(target=loop.run_forever, daemon=True).start()
    keys = plugin.SecretKeys(object(), loop)
    keys.TIMEOUT = 0.2
    try:
        assert keys("OPENROUTER_API_KEY") is None
    finally:
        loop.call_soon_threadsafe(loop.stop)
