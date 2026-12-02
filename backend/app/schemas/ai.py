"""Schemas del asistente IA (A1)."""

from datetime import date, datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field


class AiChatMessageIn(BaseModel):
    role: Literal["user", "assistant"]
    content: str = Field(min_length=1, max_length=4000)


class AiChatIn(BaseModel):
    message: str = Field(min_length=1, max_length=2000)
    conversation_id: UUID | None = None
    # Historial ligero para el modo directo. El backend lo recorta y nunca lo
    # persiste; el modo ESP32 lo ignora porque la sesión ya vive en el agente.
    history: list[AiChatMessageIn] = Field(default_factory=list, max_length=20)


class AiChatOut(BaseModel):
    # Un rechazo de la guardia de alcance no crea ni modifica conversaciones.
    conversation_id: UUID | None = None
    reply: str
    source: str = "agent"
    latency_ms: int


class AiStatusOut(BaseModel):
    enabled: bool
    online: bool
    latency_ms: float | None = None
    boot_id: str | None = None
    wifi_connected: bool | None = None
    last_ok_at: datetime | None = None
    last_agent_read_at: datetime | None = None
    # ``esp32`` usa ESP-Claw; ``direct`` llama a un LLM desde el backend.
    mode: str = "esp32"
    provider: str | None = None
    model: str | None = None
    # El panel de historial solo está disponible en modo ESP32.
    history_enabled: bool = True
    tools_enabled: bool = False
    # Límites visibles para que la UI explique la retención del historial.
    max_conversations: int = 0
    session_ttl_hours: int = 0


class AiUsageOut(BaseModel):
    limit: int
    used: int
    remaining: int
    day: date
    reset_at: datetime


class AiConversationClosedOut(BaseModel):
    conversation_id: UUID
    closed: bool = True


class AiConversationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str | None = None
    created_at: datetime
    last_used_at: datetime
    last_seq: int
    # La sesión caduca tras ``AI_AGENT_SESSION_TTL_HOURS`` sin uso. Al enviar
    # un mensaje después de esa fecha el agente rota la sesión y se pierde el
    # historial anterior; la UI lo advierte antes.
    expires_at: datetime | None = None
    expired: bool = False


class AiConversationRenameIn(BaseModel):
    title: str = Field(min_length=1, max_length=60)


class AiConversationMessageOut(BaseModel):
    seq: int
    role: str
    text: str
    truncated: bool = False


class AiConversationMessagesOut(BaseModel):
    conversation_id: UUID
    generated_at: datetime
    total: int
    returned: int
    truncated: bool = False
    messages: list[AiConversationMessageOut]


class AiQuickItem(BaseModel):
    id: str
    title: str


class AiQuickOut(BaseModel):
    id: str
    title: str
    text: str
    source: str = "system"


class AiMetricsOut(BaseModel):
    days: int
    generated_at: datetime
    requests: int
    errors: int
    by_action: dict[str, int]
    errors_by_http_status: dict[str, int]
    latency_avg_ms: float | None = None
    latency_p50_ms: int | None = None
    latency_p95_ms: int | None = None
    scope_blocked: int = 0
