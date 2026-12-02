"""Asistente IA (A1): contrato HTTP, lock, cuota, roles y contexto."""

import json
import uuid
from datetime import timedelta

import httpx
import pytest
from sqlalchemy import select, text

import app.services.ai_agent as ai_agent_pkg
from app.core.config import settings
from app.core.database import SessionLocal, engine
from app.models.ai import AiAudit, AiConversation, AiUsage
from app.models.alert import Alert
from app.models.reading import Reading
from app.services.ai_agent import direct
from app.services.ai_agent.chat import chat as chat_function
from app.services.ai_agent.client import WebImClient
from app.services.ai_agent.context import build_context
from app.services.ai_agent.status import get_status as get_status_function
from app.services.ai_agent.status import reset_status_cache
from app.utils.time import utcnow

GATE_LOCK_KEY = 7712028


class FakeAgent:
    """Servidor HTTP falso con el contrato confirmado de WebIM."""

    def __init__(
        self,
        reply: str = "Hola desde el agente",
        respond: bool = True,
        boot_id: str = "boot-1",
    ):
        self.reply = reply
        self.respond = respond
        self.boot_id = boot_id
        self.sessions: dict[str, list[dict]] = {}
        self.titles: dict[str, str] = {}
        self.status_calls = 0

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/api/status":
            self.status_calls += 1
            return httpx.Response(
                200, json={"boot_id": self.boot_id, "wifi_connected": True}
            )
        if path == "/api/webim/sessions" and request.method == "POST":
            session = uuid.uuid4().hex
            self.sessions[session] = []
            return httpx.Response(201, json={"session": session})
        if path.endswith("/messages") and "/api/webim/sessions/" in path:
            session = path.split("/")[4]
            if session not in self.sessions:
                return httpx.Response(404, json={"detail": "session not found"})
            return httpx.Response(200, json={"messages": self.sessions[session]})
        if path == "/api/webim/send" and request.method == "POST":
            payload = json.loads(request.content)
            session = payload["session"]
            if session not in self.sessions:
                return httpx.Response(404, json={"detail": "session not found"})
            messages = self.sessions[session]
            messages.append(
                {"seq": len(messages) + 1, "role": "user", "text": payload["text"]}
            )
            if self.respond:
                messages.append(
                    {
                        "seq": len(messages) + 1,
                        "role": "assistant",
                        "text": self.reply,
                    }
                )
            return httpx.Response(202, json={"run_id": 1, "state": "queued"})
        if request.method == "PATCH" and path.startswith("/api/webim/sessions/"):
            session = path.split("/")[4]
            if session not in self.sessions:
                return httpx.Response(404, json={"detail": "session not found"})
            payload = json.loads(request.content)
            self.titles[session] = payload.get("title")
            return httpx.Response(
                200, json={"session": session, "title": self.titles[session]}
            )
        if request.method == "DELETE":
            session = path.rsplit("/", 1)[-1]
            self.sessions.pop(session, None)
            self.titles.pop(session, None)
            return httpx.Response(200)
        return httpx.Response(404)


def install_agent(monkeypatch, handler) -> None:
    transport = httpx.MockTransport(handler)

    def factory() -> WebImClient:
        return WebImClient("http://127.0.0.1", transport=transport)

    monkeypatch.setitem(chat_function.__globals__, "build_client", factory)
    monkeypatch.setitem(get_status_function.__globals__, "build_client", factory)
    monkeypatch.setattr(ai_agent_pkg, "build_client", factory)


@pytest.fixture
def ai_settings(monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_enabled", True)
    monkeypatch.setattr(settings, "ai_agent_mode", "esp32")
    monkeypatch.setattr(settings, "ai_agent_url", "http://127.0.0.1")
    monkeypatch.setattr(settings, "ai_agent_timeout_seconds", 3)
    monkeypatch.setattr(settings, "ai_agent_poll_interval_seconds", 0.02)
    monkeypatch.setattr(settings, "ai_agent_daily_limit", 100)
    monkeypatch.setattr(settings, "ai_agent_max_message_chars", 500)
    monkeypatch.setattr(settings, "ai_agent_max_reply_chars", 4000)
    monkeypatch.setattr(settings, "ai_agent_max_conversations", 5)
    monkeypatch.setattr(settings, "ai_agent_boot_probe_seconds", 0.2)
    monkeypatch.setattr(settings, "ai_agent_breaker_failures", 3)
    monkeypatch.setattr(settings, "ai_agent_breaker_seconds", 30)
    reset_status_cache()
    yield
    reset_status_cache()


def configure_direct(monkeypatch) -> None:
    monkeypatch.setattr(settings, "ai_agent_mode", "direct")
    monkeypatch.setattr(settings, "ai_direct_base_url", "https://direct.test/v1")
    monkeypatch.setattr(settings, "ai_direct_api_key", "test-key")
    monkeypatch.setattr(settings, "ai_direct_model", "test-model")
    monkeypatch.setattr(settings, "ai_direct_tools_enabled", True)
    reset_status_cache()


def test_chat_creates_conversation_and_replies(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "Hola"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["reply"] == "Hola desde el agente"
    assert body["source"] == "agent"
    conversation_id = body["conversation_id"]

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        assert conversation is not None
        assert conversation.agent_session
        assert conversation.last_seq == 2
        usage = db.scalar(select(AiUsage))
        assert usage is not None and usage.count == 1

    # Segundo mensaje en la misma conversación
    second = client.post(
        "/api/v1/ai/chat",
        json={"message": "Otra", "conversation_id": conversation_id},
        headers=csrf_headers(),
    )
    assert second.status_code == 200
    assert second.json()["conversation_id"] == conversation_id

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)).count == 2
        assert db.scalar(select(AiConversation)).last_seq == 4


def test_chat_requires_csrf(client, login, ai_settings, monkeypatch):
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200
    response = client.post("/api/v1/ai/chat", json={"message": "Hola"})
    assert response.status_code == 403


def test_chat_requires_admin(
    client, create_driver, ai_settings, monkeypatch, csrf_headers
):
    install_agent(monkeypatch, FakeAgent().handler)
    _, email, password = create_driver(email="ia.driver@frostbase.local")
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": password},
        ).status_code
        == 200
    )
    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "Hola"},
        headers=csrf_headers(),
    )
    assert response.status_code == 403


def test_chat_disabled_returns_404(client, login, csrf_headers, monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_enabled", False)
    assert login().status_code == 200
    response = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert response.status_code == 404


def test_quota_is_enforced(client, login, csrf_headers, ai_settings, monkeypatch):
    monkeypatch.setattr(settings, "ai_agent_daily_limit", 1)
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 200

    second = client.post(
        "/api/v1/ai/chat", json={"message": "Otra"}, headers=csrf_headers()
    )
    assert second.status_code == 429
    assert second.headers["Retry-After"] == "3600"

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)).count == 1


def test_gate_rejects_concurrent_request(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200

    connection = engine.connect()
    try:
        connection.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": GATE_LOCK_KEY}
        )
        response = client.post(
            "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
        )
        assert response.status_code == 429
        assert response.headers["Retry-After"] == "3"
    finally:
        connection.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": GATE_LOCK_KEY}
        )
        connection.close()


def test_agent_timeout_returns_504(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    monkeypatch.setattr(settings, "ai_agent_timeout_seconds", 0.3)
    install_agent(monkeypatch, FakeAgent(respond=False).handler)
    assert login().status_code == 200
    response = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert response.status_code == 504


def test_agent_unreachable_returns_503(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    install_agent(monkeypatch, handler)
    assert login().status_code == 200
    response = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert response.status_code == 503

    status_response = client.get("/api/v1/ai/status")
    assert status_response.status_code == 200
    assert status_response.json()["online"] is False


def test_status_is_cached(client, login, ai_settings, monkeypatch):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    first = client.get("/api/v1/ai/status")
    assert first.status_code == 200
    assert first.json()["online"] is True
    assert first.json()["boot_id"] == "boot-1"
    assert first.json()["max_conversations"] == 5
    assert first.json()["session_ttl_hours"] == settings.ai_agent_session_ttl_hours
    assert agent.status_calls == 1

    second = client.get("/api/v1/ai/status")
    assert second.status_code == 200
    assert agent.status_calls == 1


def test_scope_guard_blocks_off_topic_without_agent_or_quota(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "¿Cuántos países hay en el mundo?"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "guard"
    assert body["conversation_id"] is None
    assert "Solo puedo ayudarte con datos de FrostBase" in body["reply"]
    assert body["latency_ms"] == 0
    assert agent.status_calls == 0
    assert agent.sessions == {}

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)) is None
        assert db.scalar(select(AiConversation)) is None
        audit = db.scalar(select(AiAudit).where(AiAudit.action == "chat"))
        assert audit is not None
        assert audit.detail == "scope_blocked:off_topic"
        assert audit.conversation_id is None

    metrics = client.get("/api/v1/ai/metrics", params={"days": 1})
    assert metrics.status_code == 200
    assert metrics.json()["scope_blocked"] == 1


def test_scope_guard_allows_frostbase_question(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "¿Cuántas alertas hay?"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "agent"
    assert body["conversation_id"] is not None

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)).count == 1


def test_scope_guard_can_be_disabled(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    monkeypatch.setattr(settings, "ai_agent_scope_guard_enabled", False)
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "¿Cuántos países hay en el mundo?"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    assert response.json()["source"] == "agent"
    assert response.json()["conversation_id"] is not None


def test_direct_mode_chat_uses_provider_without_esp32(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    configure_direct(monkeypatch)
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/v1/chat/completions"
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {
                        "message": {
                            "role": "assistant",
                            "content": "Hay 3 alertas activas.",
                        }
                    }
                ]
            },
        )

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(
        direct,
        "build_direct_client",
        lambda: httpx.Client(transport=transport),
    )
    monkeypatch.setitem(
        chat_function.__globals__,
        "build_client",
        lambda: (_ for _ in ()).throw(AssertionError("ESP32 no debe usarse")),
    )
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "¿Cuántas alertas hay?"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "direct"
    assert body["conversation_id"] is None
    assert body["reply"] == "Hay 3 alertas activas."
    assert len(payloads) == 1
    assert payloads[0]["model"] == "test-model"
    assert payloads[0]["tools"]
    assert any(
        item["role"] == "user" and item["content"] == "¿Cuántas alertas hay?"
        for item in payloads[0]["messages"]
    )

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)).count == 1
        assert db.scalar(select(AiConversation)) is None
        audit = db.scalar(select(AiAudit).where(AiAudit.action == "chat"))
        assert audit is not None
        assert "direct" in (audit.detail or "")


def test_direct_mode_sends_client_history(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    configure_direct(monkeypatch)
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payloads.append(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "choices": [
                    {"message": {"role": "assistant", "content": "Continuamos."}}
                ]
            },
        )

    monkeypatch.setattr(
        direct,
        "build_direct_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={
            "message": "¿Y el otro?",
            "history": [
                {"role": "user", "content": "¿Cuántos camiones hay?"},
                {"role": "assistant", "content": "Hay 3 camiones."},
            ],
        },
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    messages = payloads[0]["messages"]
    assert {"role": "user", "content": "¿Cuántos camiones hay?"} in messages
    assert {"role": "assistant", "content": "Hay 3 camiones."} in messages
    assert messages[-1] == {"role": "user", "content": "¿Y el otro?"}


def test_direct_mode_executes_tools(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    configure_direct(monkeypatch)
    payloads: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.content)
        payloads.append(payload)
        if len(payloads) == 1:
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
                            "content": "La flota está sin camiones.",
                        }
                    }
                ]
            },
        )

    monkeypatch.setattr(
        direct,
        "build_direct_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "Resumen de flota"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    assert response.json()["reply"] == "La flota está sin camiones."
    assert len(payloads) == 2
    assert payloads[1]["messages"][-1]["role"] == "tool"


def test_direct_mode_status_and_history_are_exposed(
    client, login, ai_settings, monkeypatch
):
    configure_direct(monkeypatch)
    assert login().status_code == 200

    status = client.get("/api/v1/ai/status")
    assert status.status_code == 200
    body = status.json()
    assert body["mode"] == "direct"
    assert body["online"] is True
    assert body["history_enabled"] is False
    assert body["model"] == "test-model"
    assert body["boot_id"] is None

    assert client.get("/api/v1/ai/conversations").json() == []
    missing = client.get(f"/api/v1/ai/conversations/{uuid.uuid4()}/messages")
    assert missing.status_code == 404


def test_direct_mode_scope_guard_does_not_call_provider(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    configure_direct(monkeypatch)
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(500)

    monkeypatch.setattr(
        direct,
        "build_direct_client",
        lambda: httpx.Client(transport=httpx.MockTransport(handler)),
    )
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat",
        json={"message": "¿Cuántos países hay en el mundo?"},
        headers=csrf_headers(),
    )
    assert response.status_code == 200
    assert response.json()["source"] == "guard"
    assert calls == []

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)) is None


def test_close_conversation(client, login, csrf_headers, ai_settings, monkeypatch):
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200
    created = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    conversation_id = created.json()["conversation_id"]

    closed = client.delete(
        f"/api/v1/ai/conversations/{conversation_id}", headers=csrf_headers()
    )
    assert closed.status_code == 200
    assert closed.json()["closed"] is True

    again = client.delete(
        f"/api/v1/ai/conversations/{conversation_id}", headers=csrf_headers()
    )
    assert again.status_code == 404


def test_context_contains_operational_data_without_pii(create_truck, create_device):
    truck_id = create_truck(plate="CTX-001")
    device_pk, _, _ = create_device(truck_id, device_id="ESP32-CTX-001")
    with SessionLocal() as db:
        now = utcnow()
        db.add(
            Reading(
                device_id=device_pk,
                truck_id=truck_id,
                temperature=9.0,
                humidity=50.0,
                received_at=now,
                reading_timestamp=now,
            )
        )
        db.add(
            Alert(
                truck_id=truck_id,
                alert_type="temperatura",
                status="activa",
                message="Temperatura alta",
                value=9.0,
            )
        )
        db.commit()
        context = build_context(db)

    assert "Alcance obligatorio" in context
    assert "Solo responde sobre FrostBase" in context
    assert "CTX-001" in context
    assert "fuera de rango" in context
    assert "1 alertas activas" in context
    assert "America/Tijuana" in context
    assert "@" not in context
    assert "Temperatura alta" not in context


def test_quick_list_and_deterministic_answers(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    def boom():
        raise AssertionError("Las respuestas rápidas no deben llamar al agente")

    monkeypatch.setattr(ai_agent_pkg, "build_client", boom)
    assert login().status_code == 200

    listed = client.get("/api/v1/ai/quick")
    assert listed.status_code == 200
    ids = {item["id"] for item in listed.json()}
    assert {
        "fleet-summary",
        "active-alerts",
        "active-trips",
        "critical-containers",
        "today-routes",
        "today-alerts",
    } <= ids

    response = client.post("/api/v1/ai/quick/fleet-summary", headers=csrf_headers())
    assert response.status_code == 200
    body = response.json()
    assert body["source"] == "system"
    assert "Flota:" in body["text"]
    assert "Datos del sistema" in body["text"]

    today = client.post("/api/v1/ai/quick/today-alerts", headers=csrf_headers())
    assert today.status_code == 200
    assert "Alertas de hoy" in today.json()["text"]

    unknown = client.post("/api/v1/ai/quick/no-existe", headers=csrf_headers())
    assert unknown.status_code == 404

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)) is None


def test_quick_requires_admin_and_csrf(client, create_driver, csrf_headers):
    # Sin sesión → 401 (el middleware/dependencia de rol lo rechaza).
    assert client.post("/api/v1/ai/quick/fleet-summary").status_code in (401, 403)

    _, email, password = create_driver(email="quick.driver@frostbase.local")
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": password},
        ).status_code
        == 200
    )
    denied = client.post("/api/v1/ai/quick/fleet-summary", headers=csrf_headers())
    assert denied.status_code == 403


def test_quick_requires_csrf(client, login):
    assert login().status_code == 200
    response = client.post("/api/v1/ai/quick/fleet-summary")
    assert response.status_code == 403


def test_chat_writes_audit_without_content(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200
    response = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert response.status_code == 200

    with SessionLocal() as db:
        row = db.scalar(select(AiAudit))
        assert row is not None
        assert row.action == "chat"
        assert row.status == "ok"
        assert row.http_status == 200
        assert row.latency_ms and row.latency_ms >= 0
        assert not hasattr(row, "message")


def test_busy_request_is_audited_as_error(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200

    connection = engine.connect()
    try:
        connection.execute(
            text("SELECT pg_advisory_lock(:key)"), {"key": GATE_LOCK_KEY}
        )
        response = client.post(
            "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
        )
        assert response.status_code == 429
    finally:
        connection.execute(
            text("SELECT pg_advisory_unlock(:key)"), {"key": GATE_LOCK_KEY}
        )
        connection.close()

    with SessionLocal() as db:
        row = db.scalar(select(AiAudit).where(AiAudit.action == "chat"))
        assert row.status == "error"
        assert row.http_status == 429
        assert row.detail == "busy"


def test_quick_and_metrics_are_audited(client, login, csrf_headers, ai_settings):
    assert login().status_code == 200
    assert (
        client.post(
            "/api/v1/ai/quick/fleet-summary", headers=csrf_headers()
        ).status_code
        == 200
    )
    assert (
        client.post("/api/v1/ai/quick/no-existe", headers=csrf_headers()).status_code
        == 404
    )

    response = client.get("/api/v1/ai/metrics", params={"days": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["requests"] == 2
    assert body["errors"] == 1
    assert body["by_action"]["quick"] == 2

    with SessionLocal() as db:
        assert db.query(AiAudit).count() == 2


def test_metrics_aggregates_latency_percentiles(client, login, ai_settings):
    assert login().status_code == 200
    with SessionLocal() as db:
        for index in range(1, 101):
            db.add(
                AiAudit(
                    action="chat",
                    status="ok" if index <= 90 else "error",
                    http_status=200 if index <= 90 else 500,
                    latency_ms=index,
                    created_at=utcnow(),
                )
            )
        db.commit()

    response = client.get("/api/v1/ai/metrics", params={"days": 1})
    assert response.status_code == 200
    body = response.json()
    assert body["requests"] == 100
    assert body["errors"] == 10
    assert body["by_action"] == {"chat": 100}
    assert body["errors_by_http_status"] == {"500": 10}
    assert body["latency_avg_ms"] == 50.5
    assert body["latency_p50_ms"] == 50
    assert body["latency_p95_ms"] == 95


def test_metrics_requires_admin(client, create_driver, csrf_headers):
    _, email, password = create_driver(email="metrics.driver@frostbase.local")
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": password},
        ).status_code
        == 200
    )
    response = client.get("/api/v1/ai/metrics")
    assert response.status_code == 403


def test_session_ttl_rotates_agent_session(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    monkeypatch.setattr(settings, "ai_agent_session_ttl_hours", 1)
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 200
    conversation_id = first.json()["conversation_id"]

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        old_session = conversation.agent_session
        conversation.last_used_at = utcnow() - timedelta(hours=2)
        db.add(conversation)
        db.commit()

    second = client.post(
        "/api/v1/ai/chat",
        json={"message": "Otra", "conversation_id": conversation_id},
        headers=csrf_headers(),
    )
    assert second.status_code == 200

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        assert conversation.agent_session != old_session
        assert conversation.last_seq == 2
    assert old_session not in agent.sessions
    assert len(agent.sessions) == 1


def test_chat_recovers_when_agent_forgets_session(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 200
    conversation_id = first.json()["conversation_id"]

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        old_session = conversation.agent_session
        assert old_session

    # El ESP32 reinició y olvidó la sesión (404 en /messages y /send).
    agent.sessions.clear()

    second = client.post(
        "/api/v1/ai/chat",
        json={"message": "Otra", "conversation_id": conversation_id},
        headers=csrf_headers(),
    )
    assert second.status_code == 200
    assert second.json()["conversation_id"] == conversation_id

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        assert conversation.agent_session != old_session
        assert conversation.last_seq == 2
        row = db.scalar(
            select(AiAudit).where(
                AiAudit.action == "chat",
                AiAudit.status == "ok",
                AiAudit.detail == "session_recovered",
            )
        )
        assert row is not None
    assert old_session not in agent.sessions
    assert len(agent.sessions) == 1


def test_chat_rotates_session_when_boot_id_changes(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent(boot_id="boot-1")
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 200
    conversation_id = first.json()["conversation_id"]

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        old_session = conversation.agent_session
        assert conversation.agent_boot_id == "boot-1"

    agent.boot_id = "boot-2"
    second = client.post(
        "/api/v1/ai/chat",
        json={"message": "Otra", "conversation_id": conversation_id},
        headers=csrf_headers(),
    )
    assert second.status_code == 200

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        assert conversation.agent_session != old_session
        assert conversation.agent_boot_id == "boot-2"
        assert conversation.last_seq == 2
    assert len(agent.sessions) == 1


def test_chat_truncates_and_sanitizes_long_reply(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    monkeypatch.setattr(settings, "ai_agent_max_reply_chars", 100)
    agent = FakeAgent(reply="\u0001" + "x" * 500)
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    response = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert response.status_code == 200
    reply = response.json()["reply"]
    assert len(reply) == 100
    assert "\u0001" not in reply

    with SessionLocal() as db:
        row = db.scalar(select(AiAudit).where(AiAudit.action == "chat"))
        assert row.detail == "reply_truncated"


def test_conversation_limit_closes_oldest(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    monkeypatch.setattr(settings, "ai_agent_max_conversations", 1)
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 200
    first_id = first.json()["conversation_id"]

    second = client.post(
        "/api/v1/ai/chat", json={"message": "Otra"}, headers=csrf_headers()
    )
    assert second.status_code == 200
    second_id = second.json()["conversation_id"]
    assert second_id != first_id

    with SessionLocal() as db:
        closed = db.get(AiConversation, uuid.UUID(first_id))
        active = db.get(AiConversation, uuid.UUID(second_id))
        assert closed.closed_at is not None
        assert active.closed_at is None
        assert len(agent.sessions) == 1


def test_circuit_breaker_stops_calling_dead_agent(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    monkeypatch.setattr(settings, "ai_agent_breaker_failures", 2)
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        raise httpx.ConnectError("down", request=request)

    install_agent(monkeypatch, handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 503
    second = client.post(
        "/api/v1/ai/chat", json={"message": "Otra"}, headers=csrf_headers()
    )
    assert second.status_code == 503

    calls_before = len(calls)
    third = client.post(
        "/api/v1/ai/chat", json={"message": "Tercera"}, headers=csrf_headers()
    )
    assert third.status_code == 503
    assert int(third.headers["Retry-After"]) >= 1
    assert len(calls) == calls_before

    with SessionLocal() as db:
        row = db.scalar(
            select(AiAudit).where(
                AiAudit.action == "chat",
                AiAudit.http_status == 503,
                AiAudit.detail == "breaker",
            )
        )
        assert row is not None


def test_usage_endpoint_reports_quota(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    install_agent(monkeypatch, FakeAgent().handler)
    assert login().status_code == 200
    for message in ("Hola", "Otra"):
        assert (
            client.post(
                "/api/v1/ai/chat", json={"message": message}, headers=csrf_headers()
            ).status_code
            == 200
        )

    response = client.get("/api/v1/ai/usage")
    assert response.status_code == 200
    body = response.json()
    assert body["limit"] == 100
    assert body["used"] == 2
    assert body["remaining"] == 98
    assert body["day"]
    assert "T" in body["reset_at"]


def test_usage_requires_admin(client, create_driver):
    _, email, password = create_driver(email="usage.driver@frostbase.local")
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": password},
        ).status_code
        == 200
    )
    assert client.get("/api/v1/ai/usage").status_code == 403


def test_conversations_list_and_messages(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200

    first = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    assert first.status_code == 200
    conversation_id = first.json()["conversation_id"]
    second = client.post(
        "/api/v1/ai/chat",
        json={"message": "Otra", "conversation_id": conversation_id},
        headers=csrf_headers(),
    )
    assert second.status_code == 200

    listed = client.get("/api/v1/ai/conversations")
    assert listed.status_code == 200
    items = listed.json()
    assert len(items) == 1
    assert items[0]["id"] == conversation_id
    assert items[0]["title"] is None
    assert items[0]["last_seq"] == 4
    assert items[0]["expires_at"] is not None
    assert items[0]["expired"] is False
    assert "agent_session" not in items[0]

    history = client.get(
        f"/api/v1/ai/conversations/{conversation_id}/messages",
        params={"limit": 10},
    )
    assert history.status_code == 200
    body = history.json()
    assert body["total"] == 4
    assert body["returned"] == 4
    assert body["truncated"] is False
    assert [item["role"] for item in body["messages"]] == [
        "user",
        "assistant",
        "user",
        "assistant",
    ]
    assert body["messages"][0]["text"] == "Hola"
    assert body["messages"][1]["text"] == "Hola desde el agente"

    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)).count == 2


def test_conversations_marks_expired_session(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200
    created = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    conversation_id = created.json()["conversation_id"]

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        conversation.last_used_at = utcnow() - timedelta(hours=13)
        db.add(conversation)
        db.commit()

    listed = client.get("/api/v1/ai/conversations")
    assert listed.status_code == 200
    item = listed.json()[0]
    assert item["expired"] is True
    assert item["expires_at"] is not None


def test_conversation_history_is_sanitized_and_limited(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200
    created = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    conversation_id = created.json()["conversation_id"]

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        session = conversation.agent_session
    agent.sessions[session].append(
        {"seq": 3, "role": "assistant", "text": "\u0001" + "y" * 200}
    )

    monkeypatch.setattr(settings, "ai_agent_max_reply_chars", 50)
    history = client.get(
        f"/api/v1/ai/conversations/{conversation_id}/messages",
        params={"limit": 2},
    )
    assert history.status_code == 200
    body = history.json()
    assert body["total"] == 3
    assert body["returned"] == 2
    assert body["truncated"] is True
    last = body["messages"][-1]
    assert len(last["text"]) == 50
    assert last["truncated"] is True
    assert "\u0001" not in last["text"]


def test_rename_conversation(client, login, csrf_headers, ai_settings, monkeypatch):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200
    created = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    conversation_id = created.json()["conversation_id"]

    renamed = client.patch(
        f"/api/v1/ai/conversations/{conversation_id}",
        json={"title": "  Ruta   norte "},
        headers=csrf_headers(),
    )
    assert renamed.status_code == 200
    assert renamed.json()["title"] == "Ruta norte"
    assert renamed.json()["expires_at"] is not None
    assert renamed.json()["expired"] is False

    with SessionLocal() as db:
        conversation = db.get(AiConversation, uuid.UUID(conversation_id))
        assert conversation.title == "Ruta norte"
        assert agent.titles[conversation.agent_session] == "Ruta norte"

    listed = client.get("/api/v1/ai/conversations").json()
    assert listed[0]["title"] == "Ruta norte"

    blank = client.patch(
        f"/api/v1/ai/conversations/{conversation_id}",
        json={"title": "   "},
        headers=csrf_headers(),
    )
    assert blank.status_code == 422


def test_messages_returns_404_when_agent_lost_session(
    client, login, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200
    created = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    conversation_id = created.json()["conversation_id"]
    agent.sessions.clear()

    response = client.get(f"/api/v1/ai/conversations/{conversation_id}/messages")
    assert response.status_code == 404
    assert "sesión" in response.json()["detail"]

    with SessionLocal() as db:
        row = db.scalar(select(AiAudit).where(AiAudit.action == "messages"))
        assert row is not None
        assert row.http_status == 404


def test_messages_is_free_and_requires_admin(
    client, login, create_driver, csrf_headers, ai_settings, monkeypatch
):
    agent = FakeAgent()
    install_agent(monkeypatch, agent.handler)
    assert login().status_code == 200
    created = client.post(
        "/api/v1/ai/chat", json={"message": "Hola"}, headers=csrf_headers()
    )
    conversation_id = created.json()["conversation_id"]

    for _ in range(2):
        assert (
            client.get(
                f"/api/v1/ai/conversations/{conversation_id}/messages"
            ).status_code
            == 200
        )
    with SessionLocal() as db:
        assert db.scalar(select(AiUsage)).count == 1

    client.post("/api/v1/auth/logout", headers=csrf_headers())
    _, email, password = create_driver(email="history.driver@frostbase.local")
    assert (
        client.post(
            "/api/v1/auth/login",
            json={"identifier": email, "password": password},
        ).status_code
        == 200
    )
    assert client.get("/api/v1/ai/conversations").status_code == 403
    assert (
        client.get(f"/api/v1/ai/conversations/{conversation_id}/messages").status_code
        == 403
    )
