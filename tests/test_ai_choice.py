"""One place chooses the model, and a remote choice is still gated.

The host (Datasette's /-/llm page) says which model Orpheus uses. A local
model is local; anything else sends text to its provider. Choosing it must not
send anything by itself: the setting that allows it and the per-document
consent are still required, and every default follows the choice.
"""

from __future__ import annotations

import pytest

from orpheus import engines, llm
from orpheus import api as _api
from orpheus.api import handle
from orpheus.auth import create_actor, get_actor
from orpheus.utils import OrpheusError


@pytest.fixture
def chooser():
    previous = llm.set_model_chooser(None)
    yield llm.set_model_chooser
    llm.set_model_chooser(previous)


@pytest.mark.parametrize("model, tier, provider", [
    ("llama-server/gemma", "local", "llama-server"),
    ("openrouter/mistralai/mistral-5-nano", "cloud", "openrouter"),
    ("gpt-5", "cloud", None),
])
def test_where_a_model_runs_follows_its_name(chooser, model, tier, provider):
    chooser(lambda: model)
    got = llm.chosen_model()
    assert (got["tier"], got["provider"]) == (tier, provider)


def test_no_choice_is_no_tier_and_requests_stay_local(chooser):
    assert llm.chosen_model()["tier"] is None
    assert llm.default_tier() == "local"
    chooser(lambda: None)
    assert llm.default_tier() == "local"


def test_a_host_that_fails_reads_as_no_choice(chooser):
    def broken():
        raise RuntimeError("internal db locked")
    chooser(broken)
    assert llm.chosen_model()["tier"] is None


def test_an_explicit_tier_beats_the_choice(chooser):
    chooser(lambda: "openrouter/x/y")
    assert llm.default_tier() == "cloud"
    assert llm.default_tier("local") == "local"


def test_the_chosen_cloud_model_is_what_the_engines_call(store, chooser):
    store.set_setting("cloud_llm_model", "something/old", None)
    chooser(lambda: "openrouter/mistralai/mistral-5-nano")
    config = llm.model_config(store, "cloud")
    assert config["model_id"] == "openrouter/mistralai/mistral-5-nano"
    assert config["provider"] == "openrouter"
    assert engines._llm_model_id(store, "cloud", config) == "openrouter/mistralai/mistral-5-nano"
    chooser(lambda: "llama-server/gemma")            # a local choice leaves cloud config alone
    assert engines._llm_model_id(store, "cloud", llm.model_config(store, "cloud")) == "something/old"


def _admin(store):
    return get_actor(store, create_actor(store, "Ada", actor_id="act_ada", is_admin=True))


def test_choosing_a_remote_model_sends_nothing_until_it_is_allowed(store, chooser):
    chooser(lambda: "openrouter/mistralai/mistral-5-nano")
    admin = _admin(store)
    status, state = handle(store, "GET", "/ai", actor=admin)
    assert state["where"] == "cloud" and state["needs_consent"] and not state["allowed"]
    # The gate, not the page, is what refuses.
    with pytest.raises(OrpheusError, match="disabled"):
        llm.assert_cloud_allowed(store, opt_in=True)
    handle(store, "POST", "/settings", {"cloud_ai_policy": "per_user"}, actor=admin)
    status, state = handle(store, "GET", "/ai", actor=admin)
    assert state["allowed"]
    with pytest.raises(OrpheusError, match="opt-in"):
        llm.assert_cloud_allowed(store, opt_in=False)
    llm.assert_cloud_allowed(store, opt_in=True)


def test_a_local_choice_needs_no_consent(store, chooser):
    chooser(lambda: "llama-server/gemma")
    status, state = handle(store, "GET", "/ai", actor=_admin(store))
    assert state["where"] == "local" and not state["needs_consent"] and state["allowed"]


def test_the_routing_pin_is_shown_with_a_remote_choice(store, chooser):
    chooser(lambda: "openrouter/x/y")
    store.set_setting("cloud_provider_routing", '{"only": ["mistral/eu"]}', None)
    _, state = handle(store, "GET", "/ai", actor=_admin(store))
    assert state["routing"] == {"only": ["mistral/eu"]}


def test_extraction_follows_the_choice_and_so_meets_the_gate(store, chooser, tmp_path):
    """No tier in the request: a remote choice means the cloud gate applies."""
    import orpheus.bundle as bundle_mod
    from orpheus.ingest import ingest
    admin = _admin(store)
    bundle_mod.register(store, bundle_mod.load(), actor_id="act_ada")
    bundle_mod.apply_schema(store, bundle_mod.load())
    path = tmp_path / "d.txt"
    path.write_text("Agreement between Acme Ltd and Beta plc, dated 1 May 2024.")
    document_id = ingest(store, path, actor_id="act_ada",
                         storage_root=tmp_path / "s")["document_id"]
    chooser(lambda: "openrouter/x/y")
    status, body = handle(store, "POST", f"/documents/{document_id}/extract",
                          {"engine": "llm"}, actor=admin)
    assert status >= 400 and "disabled" in str(body)          # policy is off by default
    handle(store, "POST", "/settings", {"cloud_ai_policy": "per_user"}, actor=admin)
    status, body = handle(store, "POST", f"/documents/{document_id}/extract",
                          {"engine": "llm"}, actor=admin)
    assert status >= 400 and "opt-in" in str(body)            # allowed, but not consented
    assert store.scalar("SELECT COUNT(*) FROM llm_calls") == 0   # nothing was sent


def test_the_chat_model_is_reported_separately(store, chooser):
    chooser(lambda purpose="orpheus": {"orpheus": "llama-server/a", "agent": "openai/gpt-5"}[purpose])
    _, state = handle(store, "GET", "/ai", actor=_admin(store))
    assert (state["where"], state["chat"]["where"]) == ("local", "cloud")
    assert state["chat"]["model"] == "openai/gpt-5"


def test_turning_ai_off_means_no_consent_is_asked_for(store, chooser):
    chooser(lambda: "openrouter/x/y")
    admin = _admin(store)
    handle(store, "POST", "/settings", {"ai_enabled": "off"}, actor=admin)
    _, state = handle(store, "GET", "/ai", actor=admin)
    assert state["enabled"] is False and state["needs_consent"] is False
    handle(store, "POST", "/settings", {"ai_enabled": "on"}, actor=admin)
    _, state = handle(store, "GET", "/ai", actor=admin)
    assert state["enabled"] and state["needs_consent"]
    status, body = handle(store, "POST", "/settings", {"ai_enabled": "maybe"}, actor=admin)
    assert status == 400


def test_with_ai_off_extraction_runs_rules_only_and_sends_nothing(store, chooser, tmp_path):
    import orpheus.bundle as bundle_mod
    from orpheus.ingest import ingest
    admin = _admin(store)
    bundle_mod.register(store, bundle_mod.load(), actor_id="act_ada")
    bundle_mod.apply_schema(store, bundle_mod.load())
    path = tmp_path / "d.txt"
    path.write_text("Payment of EUR 5,000 is due on 1 May 2024 under this agreement.")
    document_id = ingest(store, path, actor_id="act_ada",
                         storage_root=tmp_path / "s")["document_id"]
    chooser(lambda: "openrouter/x/y")
    handle(store, "POST", "/settings", {"cloud_ai_policy": "per_user", "ai_enabled": "off"},
           actor=admin)
    status, body = handle(store, "POST", f"/documents/{document_id}/extract",
                          {"cloud_opt_in": True}, actor=admin)
    assert status == 200 and body["tier"] == "local" and body["engine"] is None
    assert store.scalar("SELECT COUNT(*) FROM llm_calls") == 0


def _read_setup(store, tmp_path):
    import orpheus.bundle as bundle_mod
    from orpheus.ingest import ingest
    bundle_mod.register(store, bundle_mod.load(), actor_id="act_ada")
    bundle_mod.apply_schema(store, bundle_mod.load())
    path = tmp_path / "d.txt"
    path.write_text("Payment of EUR 5,000 is due on 1 May 2024 under this agreement.")
    return ingest(store, path, actor_id="act_ada", storage_root=tmp_path / "s")["document_id"]


def test_the_page_reader_uses_the_chosen_model_and_needs_consent_for_a_remote_one(
        store, chooser, tmp_path):
    admin = _admin(store)
    document_id = _read_setup(store, tmp_path)
    url = f"/documents/{document_id}/passages/1/read"
    status, body = handle(store, "POST", url, {"engine": "ai"}, actor=admin)
    assert status == 400 and "No model" in str(body)
    chooser(lambda: "openrouter/x/y")
    status, body = handle(store, "POST", url, {"engine": "ai"}, actor=admin)
    assert status >= 400 and "disabled" in str(body)
    handle(store, "POST", "/settings", {"cloud_ai_policy": "per_user"}, actor=admin)
    status, body = handle(store, "POST", url, {"engine": "ai"}, actor=admin)
    assert status >= 400 and "opt-in" in str(body)          # not assumed
    assert store.scalar("SELECT COUNT(*) FROM llm_calls") == 0
    handle(store, "POST", "/settings", {"ai_enabled": "off"}, actor=admin)
    status, body = handle(store, "POST", url, {"engine": "ai"}, actor=admin)
    assert status == 400 and "off" in str(body)
    status, body = handle(store, "POST", url, {"engine": "deterministic"}, actor=admin)
    assert status == 200                                     # patterns always work


def test_the_chat_is_offered_when_a_model_is_chosen_and_allowed(store, chooser):
    admin = _admin(store)
    chooser(lambda purpose="orpheus": "openrouter/x/y")
    assert _api._chat_ready(store) is False        # off-premise and not allowed
    handle(store, "POST", "/settings", {"cloud_ai_policy": "per_user"}, actor=admin)
    assert _api._chat_ready(store) is True
    chooser(lambda purpose="orpheus": None)
    assert _api._chat_ready(store) is False        # nothing chosen


def test_a_survey_follows_the_chosen_model_when_no_tier_is_given(store, chooser, tmp_path):
    admin = _admin(store)
    _read_setup(store, tmp_path)
    chooser(lambda: "openrouter/x/y")
    handle(store, "POST", "/settings", {"cloud_ai_policy": "per_user"}, actor=admin)
    status, body = handle(store, "POST", "/ontology/survey", {"engine": "ai"}, actor=admin)
    assert status >= 400 and "opt-in" in str(body)           # treated as off-premise
    assert "llama" not in str(body).lower()                  # not sent to the local server
