# Modo directo para Render (sin ESP32)

Esta guía permite tener dos visualizaciones del panel con el mismo código:

| Despliegue | `AI_AGENT_MODE` | Motor | Historial |
|---|---|---|---|
| Local | `esp32` | ESP-Claw en el ESP32-S3 | Sesiones del agente |
| Render | `direct` | Proveedor LLM OpenAI-compatible | Ligero, enviado por el navegador |

En Render no se configura `AI_AGENT_URL` ni se necesita túnel/Cloudflare. El
backend llama directamente al proveedor y consulta FrostBase por la base de
datos.

## 1. Requisitos

- Un API key de un proveedor compatible con OpenAI (DeepSeek, OpenAI, OpenCode
  Go u otro).
- Un proyecto de Supabase con la base de datos de FrostBase.
- El backend desplegado en Render con el mismo build.

## 2. Supabase

Copia la cadena de **Session Pooler** (puerto `5432`, IPv4):

```text
postgresql+psycopg://postgres.<project-ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require
```

No uses el Transaction Pooler `6543` para Alembic. El entrypoint aplica las
migraciones al arrancar.

## 3. Variables en Render

```env
ENVIRONMENT=production
APP_INTERNAL_PORT=10000
WEB_CONCURRENCY=1

DATABASE_URL=postgresql+psycopg://postgres.<ref>:<password>@aws-0-<region>.pooler.supabase.com:5432/postgres?sslmode=require

ALLOWED_HOSTS=<servicio>.onrender.com
CORS_ORIGINS=https://<servicio>.onrender.com
COOKIE_SECURE=true
COOKIE_SAMESITE=lax

AI_AGENT_ENABLED=true
AI_AGENT_MODE=direct
AI_DIRECT_BASE_URL=https://api.deepseek.com
AI_DIRECT_API_KEY=<api-key>
AI_DIRECT_MODEL=deepseek-chat
AI_DIRECT_TIMEOUT_SECONDS=60
AI_DIRECT_MAX_TOKENS=800
AI_DIRECT_TOOLS_ENABLED=true
AI_DIRECT_MAX_HISTORY_MESSAGES=10
AI_DIRECT_MAX_HISTORY_CHARS=8000

AI_AGENT_SCOPE_GUARD_ENABLED=true
AI_AGENT_DAILY_LIMIT=30
```

No configures `AI_AGENT_URL` en Render.

## 4. Vista local

La vista local conserva el modo ESP32:

```env
AI_AGENT_ENABLED=true
AI_AGENT_MODE=esp32
AI_AGENT_URL=http://192.168.100.52
AI_BACKEND_URL=http://<IP_LOCAL>:8050
AI_AGENT_READ_TOKEN=<token>
```

No requiere cambios en el ESP32.

## 5. Comportamiento de la UI

- Render muestra «Agente directo» y el modelo configurado.
- El panel de historial se oculta.
- El aviso de privacidad indica que los últimos mensajes se envían como
  contexto y no se guardan en FrostBase.
- El modo local mantiene «Agente en línea», historial, renombrado y borrado.

## 6. Herramientas del modo directo

El modelo puede consultar, mediante function calling:

`fleet_summary`, `alerts`, `alerts_today`, `truck_status`, `trips_active`,
`routes_today` y `thresholds`.

Las funciones reutilizan `app.services.agent_read`; no se llama a la API
`agent-read` por HTTP ni se necesita el token RO en Render.

## 7. Verificación

```text
GET /api/v1/ai/status
```

Debe devolver:

```json
{
  "enabled": true,
  "online": true,
  "mode": "direct",
  "provider": "direct",
  "model": "deepseek-chat",
  "history_enabled": false,
  "tools_enabled": true
}
```

Pruebas:

1. Chat simple.
2. «¿Cuántas alertas hay?» → datos reales.
3. «¿Cuántos países hay en el mundo?» → rechazo.
4. Segunda pregunta → incluye los últimos mensajes como contexto.
5. `GET /api/v1/ai/conversations` → `[]`.

## 8. Límites

- Render Free se duerme a los 15 min sin tráfico. Durante la prueba usa un
  monitor a `/health/ready` o acepta el arranque en frío.
- El historial ligero no sobrevive a una recarga de página.
- Si se necesita historial persistente en Render, sería una fase posterior con
  almacenamiento explícito y aviso de privacidad.
- El proveedor externo puede aplicar su propia retención de datos.
