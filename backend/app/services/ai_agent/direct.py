"""Modo directo: el backend llama a un LLM OpenAI-compatible sin ESP32.

Se usa en despliegues cloud (por ejemplo Render) donde el dispositivo de la LAN
no es alcanzable. El historial es ligero: el navegador envía los últimos
mensajes como contexto y FrostBase no persiste el texto.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import httpx
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.admin import Admin
from app.services import agent_read
from app.services.ai_agent.client import (
    AgentBusyError,
    AgentConfigError,
    AgentProtocolError,
    AgentTimeoutError,
    AgentUnavailableError,
)
from app.services.ai_agent.context import build_context
from app.services.ai_agent.prompts import DIRECT_SYSTEM_PROMPT
from app.services.ai_agent.quota import consume
from app.services.ai_agent.text import sanitize_text
from app.utils.time import utcnow

logger = logging.getLogger("frostbase.ai.direct")

MAX_TOOL_ROUNDS = 3
MAX_TOOL_CALLS_PER_ROUND = 5

_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "fleet_summary",
            "description": "Resumen actual de flota, alertas, viajes y rutas de hoy.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
    {
        "type": "function",
        "function": {
            "name": "alerts",
            "description": "Alertas activas de FrostBase.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "description": "Número máximo de alertas.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "alerts_today",
            "description": "Alertas creadas o resueltas desde la medianoche local.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 20,
                        "description": "Número máximo de alertas.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "truck_status",
            "description": "Estado, última lectura, umbrales y alertas de un camión.",
            "parameters": {
                "type": "object",
                "properties": {
                    "truck_id": {
                        "type": "integer",
                        "minimum": 1,
                        "description": "ID interno del camión.",
                    }
                },
                "required": ["truck_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "trips_active",
            "description": "Viajes en curso y su progreso.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "Número máximo de viajes.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "routes_today",
            "description": "Rutas de hoy, puntos y entregas pendientes.",
            "parameters": {
                "type": "object",
                "properties": {
                    "limit": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 10,
                        "description": "Número máximo de rutas.",
                    }
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "thresholds",
            "description": "Umbrales globales y por camión.",
            "parameters": {"type": "object", "properties": {}},
        },
    },
]

_last_ok_at: datetime | None = None
_last_latency_ms: int | None = None


@dataclass
class DirectReply:
    reply: str
    latency_ms: int
    truncated: bool = False
    conversation_id: None = None


def reset_direct_state() -> None:
    global _last_ok_at, _last_latency_ms
    _last_ok_at = None
    _last_latency_ms = None


def get_status() -> dict:
    return {
        "enabled": settings.ai_agent_enabled,
        "online": settings.ai_direct_configured,
        "latency_ms": _last_latency_ms,
        "boot_id": None,
        "wifi_connected": None,
        "last_ok_at": _last_ok_at,
        "mode": "direct",
        "provider": "direct",
        "model": settings.ai_direct_model or None,
        "history_enabled": False,
        "tools_enabled": settings.ai_direct_tools_enabled,
    }


def _bounded_limit(arguments: dict[str, Any], default: int, maximum: int) -> int:
    try:
        value = int(arguments.get("limit", default))
    except (TypeError, ValueError):
        value = default
    return max(1, min(maximum, value))


def _execute_tool(db: Session, name: str, arguments: Any) -> dict[str, Any]:
    if isinstance(arguments, str):
        try:
            parsed = json.loads(arguments or "{}")
        except json.JSONDecodeError:
            return {"error": "Argumentos inválidos"}
    elif isinstance(arguments, dict):
        parsed = arguments
    else:
        parsed = {}

    if name == "fleet_summary":
        return agent_read.fleet_summary(db).model_dump(mode="json")
    if name == "alerts":
        limit = _bounded_limit(parsed, 10, 20)
        return agent_read.alerts(db, limit=limit).model_dump(mode="json")
    if name == "alerts_today":
        limit = _bounded_limit(parsed, 10, 20)
        return agent_read.alerts_today(db, limit=limit).model_dump(mode="json")
    if name == "truck_status":
        try:
            truck_id = int(parsed.get("truck_id", 0))
        except (TypeError, ValueError):
            return {"error": "truck_id inválido"}
        result = agent_read.truck_status(db, truck_id)
        return (
            result.model_dump(mode="json")
            if result is not None
            else {"error": "Camión no encontrado"}
        )
    if name == "trips_active":
        limit = _bounded_limit(parsed, 5, 10)
        return agent_read.active_trips(db, limit=limit).model_dump(mode="json")
    if name == "routes_today":
        limit = _bounded_limit(parsed, 6, 10)
        return agent_read.routes_today(db, limit=limit).model_dump(mode="json")
    if name == "thresholds":
        return agent_read.thresholds(db).model_dump(mode="json")
    return {"error": f"Herramienta desconocida: {name}"}


def _prepare_history(history: list[dict] | None) -> list[dict[str, str]]:
    if not history:
        return []

    cleaned: list[dict[str, str]] = []
    max_messages = max(1, settings.ai_direct_max_history_messages)
    max_chars = max(1, settings.ai_direct_max_history_chars)
    max_message_chars = max(1, settings.ai_agent_max_reply_chars)

    for item in history:
        if not isinstance(item, dict):
            continue
        role = str(item.get("role") or "").strip().lower()
        if role not in {"user", "assistant"}:
            continue
        content = str(item.get("content") or "").strip()
        if not content:
            continue
        cleaned.append({"role": role, "content": content[:max_message_chars]})

    cleaned = cleaned[-max_messages:]
    total = sum(len(item["content"]) for item in cleaned)
    while cleaned and total > max_chars:
        removed = cleaned.pop(0)
        total -= len(removed["content"])
    return cleaned


def _build_messages(
    db: Session,
    message: str,
    history: list[dict] | None,
) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = [
        {"role": "system", "content": DIRECT_SYSTEM_PROMPT},
        {
            "role": "system",
            "content": "Datos operativos actuales de FrostBase:\n" + build_context(db),
        },
    ]
    messages.extend(_prepare_history(history))
    messages.append({"role": "user", "content": message})
    return messages


def build_direct_client() -> httpx.Client:
    if not settings.ai_direct_configured:
        raise AgentConfigError(
            "El modo directo no está configurado: faltan AI_DIRECT_BASE_URL, "
            "AI_DIRECT_API_KEY o AI_DIRECT_MODEL"
        )
    return httpx.Client(
        timeout=httpx.Timeout(
            float(settings.ai_direct_timeout_seconds),
            connect=settings.ai_direct_connect_timeout_seconds,
        ),
        headers={
            "Authorization": f"Bearer {settings.ai_direct_api_key}",
            "Content-Type": "application/json",
        },
        follow_redirects=False,
    )


def _completion_url() -> str:
    base = settings.ai_direct_base_url.rstrip("/")
    if not base:
        raise AgentConfigError("AI_DIRECT_BASE_URL no está configurada")
    return f"{base}/chat/completions"


def _request_completion(
    client: httpx.Client,
    messages: list[dict[str, Any]],
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "model": settings.ai_direct_model,
        "messages": messages,
        "max_tokens": max(1, settings.ai_direct_max_tokens),
        "temperature": 0.2,
        "stream": False,
    }
    if settings.ai_direct_tools_enabled:
        payload["tools"] = _TOOLS
        payload["tool_choice"] = "auto"

    try:
        response = client.post(_completion_url(), json=payload)
    except httpx.ConnectError as exc:
        raise AgentUnavailableError(
            "No se pudo conectar con el proveedor del asistente"
        ) from exc
    except httpx.TimeoutException as exc:
        raise AgentTimeoutError(
            "El proveedor del asistente no respondió dentro del tiempo esperado"
        ) from exc

    if response.status_code in {401, 403}:
        raise AgentConfigError("La API key del proveedor directo no es válida")
    if response.status_code == 429:
        raise AgentBusyError("El proveedor del asistente está limitando las consultas")
    if response.status_code >= 400:
        raise AgentProtocolError(
            f"El proveedor del asistente respondió {response.status_code}"
        )

    try:
        payload = response.json()
    except ValueError as exc:
        raise AgentProtocolError(
            "El proveedor del asistente devolvió una respuesta inválida"
        ) from exc
    if not isinstance(payload, dict):
        raise AgentProtocolError("El proveedor devolvió una respuesta inválida")
    return payload


def _message_content(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            str(part.get("text") or "")
            for part in content
            if isinstance(part, dict) and part.get("type") == "text"
        ]
        return "".join(parts)
    return ""


def _complete_with_tools(
    db: Session,
    client: httpx.Client,
    messages: list[dict[str, Any]],
) -> str:
    for _ in range(MAX_TOOL_ROUNDS):
        payload = _request_completion(client, messages)
        choices = payload.get("choices")
        if not isinstance(choices, list) or not choices:
            raise AgentProtocolError("El proveedor no devolvió una respuesta")
        choice = choices[0] if isinstance(choices[0], dict) else {}
        message = choice.get("message") or {}
        tool_calls = message.get("tool_calls") or []

        if not tool_calls:
            content = _message_content(message).strip()
            if content:
                return content
            raise AgentProtocolError("El proveedor devolvió una respuesta vacía")

        messages.append(
            {
                "role": "assistant",
                "content": message.get("content"),
                "tool_calls": tool_calls,
            }
        )
        for call in tool_calls[:MAX_TOOL_CALLS_PER_ROUND]:
            function = call.get("function") or {}
            result = _execute_tool(
                db,
                str(function.get("name") or ""),
                function.get("arguments"),
            )
            messages.append(
                {
                    "role": "tool",
                    "tool_call_id": call.get("id"),
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                }
            )

    raise AgentProtocolError(
        "El proveedor no completó la consulta después de varias herramientas"
    )


def chat_direct(
    db: Session,
    admin: Admin,
    message: str,
    *,
    history: list[dict] | None = None,
) -> DirectReply:
    global _last_ok_at, _last_latency_ms

    if not settings.ai_direct_configured:
        raise AgentConfigError(
            "El modo directo no está configurado: faltan AI_DIRECT_BASE_URL, "
            "AI_DIRECT_API_KEY o AI_DIRECT_MODEL"
        )

    today = datetime.now(settings.tz).date()
    consume(
        db,
        admin_id=admin.id,
        day=today,
        limit=settings.ai_agent_daily_limit,
    )

    messages = _build_messages(db, message, history)
    started = time.perf_counter()
    try:
        with build_direct_client() as client:
            reply = _complete_with_tools(db, client, messages)
    except Exception:
        logger.exception("Fallo del proveedor directo del asistente")
        raise

    latency_ms = int((time.perf_counter() - started) * 1000)
    reply_text, truncated = sanitize_text(
        reply, limit=settings.ai_agent_max_reply_chars
    )
    _last_ok_at = utcnow()
    _last_latency_ms = latency_ms
    return DirectReply(reply=reply_text, latency_ms=latency_ms, truncated=truncated)
