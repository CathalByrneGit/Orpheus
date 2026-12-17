"""The search box and the settings page: who sees what, who may change what."""

from __future__ import annotations

import pytest

from orpheus import api
from test_route_sweep import world  # noqa: F401 - fixture


def get(w, who, path, **body):
    return api.handle(w["store"], "GET", path, body, actor=w[who])


def post(w, who, path, **body):
    return api.handle(w["store"], "POST", path, body, actor=w[who])


def test_search_finds_text_in_a_document_the_reader_may_see(world):  # noqa: F811
    status, found = get(world, "stranger", "/search", q="is a supplier")
    assert status == 200
    assert [h["document_id"] for h in found["text"]] == [world["shared"]]


def test_search_does_not_find_text_in_a_document_the_reader_may_not_see(world):  # noqa: F811
    status, found = get(world, "stranger", "/search", q="SECRETWORD agreement")
    assert status == 200
    assert found["text"] == found["pages"] == found["documents"] == []
    assert get(world, "root", "/search", q="SECRETWORD agreement")[1]["text"]


def test_wildcards_are_searched_for_literally(world):  # noqa: F811
    assert get(world, "root", "/search", q="%")[1]["text"] == []


@pytest.mark.parametrize("call, path", [
    (get, "/settings"), (post, "/settings")])
def test_settings_are_for_administrators(world, call, path):  # noqa: F811
    status, _ = call(world, "stranger", path, cloud_ai_policy="org_allow")
    assert status == 403
    assert world["store"].setting("cloud_ai_policy", None) != "org_allow"


def test_an_administrator_can_point_at_a_local_server(world):  # noqa: F811
    status, saved = post(world, "root", "/settings", extraction_engine="chat")
    assert status == 200
    assert saved["extraction_engine"] == "chat"
    assert world["store"].setting("extraction_engine") == "chat"


@pytest.mark.parametrize("bad", [
    {"cloud_ai_policy": "whenever"},
    {"extraction_engine": "nonsense"},
    {"cloud_ai_policy": "sure"},
])
def test_a_bad_value_saves_nothing(world, bad):  # noqa: F811
    status, _ = post(world, "root", "/settings",
                     **{"extraction_engine": "chat", **bad})
    assert status == 400
    assert world["store"].setting("extraction_engine", None) is None


def _serve(handler):
    import threading
    from http.server import HTTPServer
    server = HTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


def test_a_redirect_from_the_model_server_is_refused():
    import urllib.error
    from http.server import BaseHTTPRequestHandler
    from orpheus import engines
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            seen.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(302)
            self.send_header("Location", "/elsewhere")
            self.end_headers()

        def do_GET(self):
            seen.append(self.path)

        def log_message(self, *args):
            pass

    server = _serve(Handler)
    try:
        with pytest.raises(urllib.error.HTTPError):
            engines._post_chat(f"http://127.0.0.1:{server.server_port}/v1", None, {}, "local")
        assert seen == ["/v1/chat/completions"]
    finally:
        server.shutdown()


def test_an_empty_reply_is_an_error_and_thinking_is_off():
    import json
    from http.server import BaseHTTPRequestHandler
    from orpheus import engines
    from orpheus.utils import OrpheusError
    sent = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            sent.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            body = json.dumps({"choices": [{"message": {"content": ""}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = _serve(Handler)
    try:
        with pytest.raises(OrpheusError, match="empty reply"):
            engines._post_chat(f"http://127.0.0.1:{server.server_port}/v1", None, {}, "local")
        assert sent[0]["chat_template_kwargs"] == {"enable_thinking": False}
    finally:
        server.shutdown()


def test_without_datasette_there_is_no_local_model(world):  # noqa: F811
    from orpheus import localmodel
    from orpheus.utils import OrpheusError
    assert localmodel.model_id(world["store"]) is None
    with pytest.raises(OrpheusError, match="served by Datasette"):
        localmodel.ask(world["store"], "system", "text")
