"""Pinning a cloud call to a region, and refusing when that cannot be done.

OpenRouter chooses where a request runs unless told otherwise. The setting is a
residency control, so what matters is that it is applied where it can be, that
it is written on the audit row, and that every path which cannot apply it stops
instead of carrying on unpinned.
"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from orpheus import engines, llm
from orpheus.ingest import ingest
from orpheus.population import populate
from orpheus.utils import OrpheusError

EU = {"only": ["mistral/eu"], "allow_fallbacks": False}


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    for name in ("ORPHEUS_CLOUD_PROVIDER_ROUTING", "ORPHEUS_CLOUD_API_KEY",
                 "OPENROUTER_API_KEY", "ORPHEUS_CLOUD_PROVIDER"):
        monkeypatch.delenv(name, raising=False)


# -- reading the setting -----------------------------------------------------

def test_no_setting_means_no_routing(store):
    assert llm.provider_routing(store) is None
    assert llm.provider_routing(None) is None


def test_the_setting_is_a_json_object(store):
    store.set_setting("cloud_provider_routing", json.dumps(EU))
    assert llm.provider_routing(store) == EU


def test_the_environment_can_set_it(store, monkeypatch):
    monkeypatch.setenv("ORPHEUS_CLOUD_PROVIDER_ROUTING", json.dumps(EU))
    assert llm.provider_routing(store) == EU


@pytest.mark.parametrize("raw,match", [("{not json", "not valid JSON"),
                                       ('["mistral/eu"]', "JSON object")])
def test_a_malformed_setting_is_an_error_not_silence(store, raw, match):
    store.set_setting("cloud_provider_routing", raw)
    with pytest.raises(OrpheusError, match=match):
        llm.provider_routing(store)


def test_an_empty_object_means_no_routing(store):
    store.set_setting("cloud_provider_routing", "{}")
    assert llm.provider_routing(store) is None


def test_only_the_cloud_tier_carries_routing(store):
    store.set_setting("cloud_provider_routing", json.dumps(EU))
    assert llm.model_config(store, "cloud")["routing"] == EU
    assert "routing" not in llm.model_config(store, "local")


# -- the llm engine ----------------------------------------------------------

def test_an_openrouter_model_gets_the_provider_option():
    kwargs: dict = {}
    engines._apply_routing(SimpleNamespace(needs_key="openrouter"), kwargs, EU)
    assert kwargs["provider"] == EU


@pytest.mark.parametrize("needs_key", ["gemini", "anthropic", None])
def test_any_other_model_is_refused_rather_than_sent_unpinned(needs_key):
    with pytest.raises(OrpheusError, match="not an OpenRouter model"):
        engines._apply_routing(SimpleNamespace(needs_key=needs_key), {}, EU)


@pytest.mark.parametrize("engine", ["langextract", "anthropic"])
def test_engines_that_cannot_pass_it_on_refuse(engine):
    with pytest.raises(OrpheusError, match=f"the {engine} engine cannot"):
        engines._refuse_routing({"routing": EU}, engine)
    engines._refuse_routing({"routing": None}, engine)       # no setting, no objection
    engines._refuse_routing({}, engine)


# -- the chat engine ---------------------------------------------------------

@pytest.fixture
def doc(store, tmp_path):
    store.insert("actors", {"actor_id": "act_t", "display_name": "T", "is_admin": 1,
                            "created_at": "2026-01-01T00:00:00Z"})
    path = tmp_path / "a.txt"
    path.write_text("Ardmore Digital Limited signed on 4 February 2026.")
    document_id = ingest(store, path, actor_id="act_t", storage_root=tmp_path / "s")["document_id"]
    store.set_setting("extraction_engine", "chat")
    store.set_setting("cloud_ai_policy", "per_user")
    return store, document_id


@pytest.fixture
def sent(monkeypatch):
    seen = {}

    def fake(base_url, api_key, payload, tier="cloud"):
        seen.update(base_url=base_url, payload=payload)
        return '{"extractions": []}'

    monkeypatch.setattr(engines, "_post_chat", fake)
    return seen


def test_the_payload_carries_the_routing_to_openrouter(doc, sent):
    store, document_id = doc
    store.set_setting("cloud_base_url", "https://openrouter.ai/api/v1")
    store.set_setting("cloud_provider_routing", json.dumps(EU))
    populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert sent["payload"]["provider"] == EU


def test_without_the_setting_the_payload_has_no_provider_field(doc, sent):
    store, document_id = doc
    store.set_setting("cloud_base_url", "https://openrouter.ai/api/v1")
    populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert "provider" not in sent["payload"]


def test_another_endpoint_is_refused_and_nothing_is_sent(doc, sent):
    store, document_id = doc
    store.set_setting("cloud_base_url", "https://api.example.com/v1")
    store.set_setting("cloud_provider_routing", json.dumps(EU))
    with pytest.raises(OrpheusError, match="endpoint is not OpenRouter"):
        populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert sent == {}


def test_a_lookalike_host_is_not_openrouter(doc, sent):
    store, document_id = doc
    store.set_setting("cloud_base_url", "https://openrouter.ai.evil.example/v1")
    store.set_setting("cloud_provider_routing", json.dumps(EU))
    with pytest.raises(OrpheusError, match="endpoint is not OpenRouter"):
        populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert sent == {}


def test_the_audit_row_says_where_the_call_was_pinned(doc, sent):
    store, document_id = doc
    store.set_setting("cloud_base_url", "https://openrouter.ai/api/v1")
    store.set_setting("cloud_provider_routing", json.dumps(EU))
    populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    row = store.query("SELECT provider FROM llm_calls")[0]
    assert "mistral/eu" in row["provider"] and '"allow_fallbacks":false' in row["provider"]


def test_the_gate_still_comes_first(doc, sent):
    store, document_id = doc
    store.set_setting("cloud_ai_policy", "disabled")
    store.set_setting("cloud_base_url", "https://openrouter.ai/api/v1")
    store.set_setting("cloud_provider_routing", "{broken")
    with pytest.raises(OrpheusError, match="Cloud processing is disabled"):
        populate(store, document_id, tier="cloud", opt_in=True, actor_id="act_t")
    assert sent == {}
