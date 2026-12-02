"""Modo directo del asistente: historial ligero y bucle de herramientas."""

import json

import httpx

from app.services.ai_agent import direct


class FakeModel:
    def __init__(self, payload):
        self.payload = payload

    def model_dump(self, *, mode="json"):
        return self.payload


def test_prepare_history_filters_roles_and_limits(monkeypatch):
    monkeypatch.setattr(direct.settings, "ai_direct_max_history_messages", 3)
    monkeypatch.setattr(direct.settings, "ai_direct_max_history_chars", 10)
    history = [
        {"role": "system", "content": "ignorar"},
        {"role": "user", "content": "uno"},
        {"role": "assistant", "content": "dos"},
        {"role": "user", "content": "tres"},
        {"role": "assistant", "content": "cuatro"},
    ]
    prepared = direct._prepare_history(history)
    assert prepared == [
        {"role": "user", "content": "tres"},
        {"role": "assistant", "content": "cuatro"},
    ]


def test_build_direct_client_sets_authorization(monkeypatch):
    monkeypatch.setattr(direct.settings, "ai_direct_base_url", "https://direct.test/v1")
    monkeypatch.setattr(direct.settings, "ai_direct_api_key", "test-key")
    monkeypatch.setattr(direct.settings, "ai_direct_model", "test-model")
    client = direct.build_direct_client()
    try:
        assert client.headers["Authorization"] == "Bearer test-key"
    finally:
        client.close()


def test_execute_tool_reuses_agent_read(monkeypatch):
    monkeypatch.setattr(
        direct.agent_read,
        "fleet_summary",
        lambda db: FakeModel({"trucks_total": 3}),
    )
    result = direct._execute_tool(None, "fleet_summary", {})
    assert result == {"trucks_total": 3}


def test_complete_with_tools_executes_function_call(monkeypatch):
    monkeypatch.setattr(direct.settings, "ai_direct_base_url", "https://direct.test/v1")
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        calls.append(payload)
        if len(calls) == 1:
            return httpx.Response(
                200,
                json={
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "call-1",
                                        "type": "function",
                                        "function": {
                                            "name": "fleet_summary",
                                            "arguments": "{}",
                                        },
                                    }
                                ],
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Hay 3 camiones.",
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        direct,
        "_execute_tool",
        lambda db, name, arguments: {"trucks_total": 3},
    )
    client = httpx.Client(transport=httpx.MockTransport(handler))
    messages = [{"role": "user", "content": "¿Cuántos camiones hay?"}]
    reply = direct._complete_with_tools(None, client, messages)

    assert reply == "Hay 3 camiones."
    assert len(calls) == 2
    assert calls[0]["tools"]
    assert calls[1]["messages"][-1]["role"] == "tool"
    assert "trucks_total" in calls[1]["messages"][-1]["content"]


def test_provider_http_error_maps_to_agent_error(monkeypatch):
    monkeypatch.setattr(direct.settings, "ai_direct_base_url", "https://direct.test/v1")

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": "bad key"})

    client = httpx.Client(transport=httpx.MockTransport(handler))
    try:
        direct._request_completion(client, [])
    except direct.AgentConfigError as exc:
        assert "API key" in str(exc)
    else:
        raise AssertionError("Se esperaba AgentConfigError")
