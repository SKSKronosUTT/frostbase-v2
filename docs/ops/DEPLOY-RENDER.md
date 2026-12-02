# Despliegue gratuito en Render + Supabase

Esta guía deja FrostBase en línea sin pagar mensualidad:

| Pieza | Servicio | Plan | Para qué |
|---|---|---|---|
| Aplicación (API + panel web) | [Render](https://render.com) | Free (Docker) | Sirve el panel y la API en HTTPS |
| Base de datos PostgreSQL | [Supabase](https://supabase.com) | Free | Guarda camiones, lecturas, alertas, etc. |
| Simulador IoT | Tu computadora | — | Envía lecturas a la API en línea |
| PythonAnywhere | — | — | **No se usa** |

La imagen Docker ya construye el frontend y sirve todo desde el mismo dominio,
así que no hay que desplegar el panel por separado.

> **Alternativa sin Blueprint:** si prefieres no usar `render.yaml`, crea el
> servicio a mano con los mismos valores de la tabla de variables de entorno.

---

## 1. Crear la base de datos en Supabase

1. Entra a <https://supabase.com>, crea un proyecto y guarda la contraseña de
   la base de datos.
2. Elige una región cercana a Render. Si Supabase te muestra `us-east-2`,
   usa la región **Ohio** de Render (`render.yaml` ya la trae); si usas otra,
   cambia `region` en `render.yaml`.
3. Ve a **Project Settings → Database → Connection string** y copia la cadena
   del **Session pooler** (puerto **5432**), no la conexión directa.
   - La conexión directa de Supabase es solo IPv6; Render gratuito no puede
     usarla.
   - El Session pooler sí es IPv4 y soporta las sentencias preparadas y los
     `advisory locks` que usan Alembic y el watcher.
   - Evita el **Transaction pooler** (puerto 6543): no soporta `advisory locks`.

   | Tipo | Host de ejemplo | ¿Sirve? |
   |---|---|---|
   | Direct connection | `db.TUREF.supabase.co:5432` | ❌ Solo IPv6 |
   | **Session pooler** | `aws-0-REGION.pooler.supabase.com:5432` | ✅ Recomendada |
   | Transaction pooler | `aws-0-REGION.pooler.supabase.com:6543` | ❌ Sin advisory locks |

   La diferencia clave: el Session pooler usa el host
   `*.pooler.supabase.com` y el usuario `postgres.TUREF`; la conexión directa
   usa `db.TUREF.supabase.co` y el usuario `postgres`.

4. La cadena correcta se parece a:

   ```text
   postgresql://postgres.TUREF:PASSWORD@aws-0-us-west-1.pooler.supabase.com:5432/postgres
   ```

5. Añade `?sslmode=require` al final y codifica los caracteres especiales de la
   contraseña (`@` → `%40`, `:` → `%3A`, `/` → `%2F`, `#` → `%23`). No hace falta
   cambiar el esquema: la app acepta `postgresql://` y lo normaliza al driver
   `psycopg` 3.

   ```text
   DATABASE_URL=postgresql://postgres.TUREF:PASSWORD@aws-0-us-west-1.pooler.supabase.com:5432/postgres?sslmode=require
   ```

6. No actives **Network Restrictions**: Render usa IPs de salida dinámicas.

> En el plan gratuito Supabase pausa el proyecto tras 7 días sin actividad. El
> simulador o las visitas al panel lo mantienen despierto.

---

## 2. Generar los secretos

En tu computadora:

```bash
python -c "import secrets; print('SECRET_KEY=' + secrets.token_urlsafe(64)); print('DEVICE_KEY_PEPPER=' + secrets.token_urlsafe(64)); print('ADMIN_PASSWORD=' + secrets.token_urlsafe(18))"
```

Guarda los tres valores; los pegarás en Render. `ADMIN_PASSWORD` es la
contraseña del primer administrador (se pedirá cambiarla al entrar).

---

## 3. Desplegar en Render

### Opción A · Blueprint (recomendada)

1. Sube la rama con estos cambios a GitHub.
2. En Render: **New → Blueprint** y conecta el repositorio.
3. Render detecta `render.yaml`. Completa los valores `sync: false`:
   - `DATABASE_URL`: la cadena del paso 1.
   - `SECRET_KEY`, `DEVICE_KEY_PEPPER`, `ADMIN_PASSWORD`: los del paso 2.
   - `AI_DIRECT_API_KEY`: la API key de DeepSeek (solo si vas a usar el agente
     de IA; no la subas a GitHub).
4. Elige el plan **Free** y confirma. Render construye la imagen Docker
   (frontend incluido) y ejecuta las migraciones de Alembic al arrancar.
5. Espera a que el estado sea **Live**. La URL será algo como
   `https://frostbase.onrender.com`.

> **Nunca escribas la contraseña en `render.yaml` ni la subas a GitHub.** Los
> valores `sync: false` se guardan solo en Render. Si el servicio ya existe,
> edítalos en **Dashboard → tu servicio → Environment**, guarda y Render
> redesplegará solo.

### Opción B · Servicio manual

**New → Web Service** → repositorio → **Runtime: Docker**:

| Campo | Valor |
|---|---|
| Dockerfile Path | `docker/Dockerfile` |
| Docker Context | `.` |
| Health Check Path | `/health/ready` |
| Plan | Free |

Y define estas variables en **Environment**:

| Variable | Valor |
|---|---|
| `ENVIRONMENT` | `production` |
| `DATABASE_URL` | Cadena de Supabase (paso 1) |
| `SECRET_KEY` | Secreto de 64+ caracteres |
| `DEVICE_KEY_PEPPER` | Secreto de 64+ caracteres |
| `ADMIN_USERNAME` | `admin` |
| `ADMIN_EMAIL` | `admin@frostbase.local` |
| `ADMIN_PASSWORD` | Contraseña de 12+ caracteres |
| `COOKIE_SECURE` | `true` |
| `COOKIE_SAMESITE` | `lax` |
| `APP_INTERNAL_PORT` | `10000` (Render inyecta `PORT`; este es solo respaldo) |
| `CORS_ORIGINS` | `https://frostbase.onrender.com` (ajusta a tu URL real) |
| `AUTO_CREATE_TABLES` | `false` |
| `SEED_DEMO_DATA` | `false` |
| `WEB_CONCURRENCY` | `1` |
| `ENABLE_INPROCESS_WATCHER` | `true` |
| `FORWARDED_ALLOW_IPS` | `*` |
| `ALLOWED_HOSTS` | `*.onrender.com,localhost,127.0.0.1` |
| `RATE_LIMIT_BACKEND` | `memory` |
| `DB_POOL_SIZE` | `5` |
| `DB_MAX_OVERFLOW` | `5` |
| `DB_POOL_TIMEOUT` | `10` |

Si usas un dominio propio, agrégalo a `ALLOWED_HOSTS`. Si el panel se sirviera
desde otro dominio distinto al de la API, agrega ese origen a `CORS_ORIGINS`;
con el mismo dominio no es necesario.

### Agente de IA en modo directo

Render no puede alcanzar el ESP32 de la LAN, así que el backend llama
directamente a un proveedor compatible con OpenAI. `render.yaml` ya incluye
estas variables; si configuras el servicio a mano, agrégalas:

| Variable | Valor |
|---|---|
| `AI_AGENT_ENABLED` | `true` |
| `AI_AGENT_MODE` | `direct` |
| `AI_DIRECT_BASE_URL` | `https://api.deepseek.com` |
| `AI_DIRECT_API_KEY` | Tu API key de DeepSeek (**solo en Render**) |
| `AI_DIRECT_MODEL` | `deepseek-chat` |
| `AI_DIRECT_TIMEOUT_SECONDS` | `60` |
| `AI_DIRECT_MAX_TOKENS` | `800` |
| `AI_DIRECT_TOOLS_ENABLED` | `true` |
| `AI_DIRECT_MAX_HISTORY_MESSAGES` | `10` |
| `AI_DIRECT_MAX_HISTORY_CHARS` | `8000` |
| `AI_AGENT_SCOPE_GUARD_ENABLED` | `true` |
| `AI_AGENT_DAILY_LIMIT` | `30` |

En modo directo **no configures `AI_AGENT_URL`** ni `AI_AGENT_TOKEN`: el
navegador no recibe la API key, todo pasa por el backend. La guía específica
del agente está en [docs/ai/MODO-DIRECTO.md](../ai/MODO-DIRECTO.md).

### ¿Por qué estas variables?

- `WEB_CONCURRENCY=1`: el plan gratuito tiene 512 MB de RAM. Un solo worker
  basta para un proyecto escolar y evita duplicar el watcher.
- `ENABLE_INPROCESS_WATCHER=true`: Render Free no tiene workers de fondo. El
  watcher (desconexiones, puertas y retención) corre dentro de la app usando un
  `advisory lock` de PostgreSQL, así que nunca hay dos instancias trabajando.
- `FORWARDED_ALLOW_IPS=*`: Render termina TLS y reenvía el tráfico; sin esto la
  app vería la IP del proxy en lugar de la del visitante.
- `DB_POOL_*=5`: evita agotar las conexiones del plan gratuito de Supabase.
- `AI_AGENT_MODE=direct`: el backend habla con DeepSeek por HTTPS; no hay que
  exponer el ESP32 ni abrir túneles. La API key nunca llega al navegador.
- `AI_AGENT_DAILY_LIMIT=30`: limita el consumo de la API del proveedor durante
  las demos.

---

## 4. Verificar el despliegue

Abre `https://TU-SERVICIO.onrender.com/health/ready`. Debe responder:

```json
{"status": "ready", "service": "FrostBase", "schema": "..."}
```

Luego entra al panel, inicia sesión con `admin` y la contraseña que definiste,
y cámbiala cuando la app lo pida.

### Opcional: datos de demostración

Para una presentación rápida, en el **primer** despliegue puedes usar:

```env
ENVIRONMENT=development
SEED_DEMO_DATA=true
```

El arranque crea camiones, conductores, rutas y las claves de los dispositivos
demo, que aparecen en los **Logs** de Render con la marca
`DEMO DEVICE KEY`. Después puedes volver a `ENVIRONMENT=production` y
`SEED_DEMO_DATA=false`; los datos ya creados se conservan.

### Verificar el agente de IA

Con sesión de administrador, consulta:

```text
GET https://TU-SERVICIO.onrender.com/api/v1/ai/status
```

Debe devolver algo como:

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

Si `enabled` es `true` pero `online` es `false`, revisa `AI_DIRECT_API_KEY`,
`AI_DIRECT_BASE_URL` y los logs de Render. Un `401` del proveedor suele indicar
una API key inválida o sin saldo.

---

## 5. Conectar el simulador IoT (desde tu computadora)

El simulador puede correr localmente y enviar a la API en línea. Así no
necesitas otro servicio en la nube.

```bash
cd iot-simulator
pip install -r requirements.txt
cp .env.example .env
```

Edita `iot-simulator/.env`:

```env
FROSTBASE_API_URL=https://TU-SERVICIO.onrender.com/api/v1
DEVICE_ID=ESP32-DEMO-001
DEVICE_KEY=la-clave-larga-del-dispositivo
REQUEST_TIMEOUT=30
```

- **Con datos demo:** copia la clave `ESP32-DEMO-001` que salió en los logs.
- **Con datos propios:** crea un camión y un dispositivo en el panel
  (**Flota → dispositivo**). La clave se muestra al crear el dispositivo o al
  usar **Rotar clave**; guárdala.

Con el plan gratuito Render “duerme” tras ~15 minutos sin visitas y la primera
petición puede tardar ~50 segundos. Por eso `REQUEST_TIMEOUT=30`. Si necesitas
que el simulador envíe sin pausas, abre el panel antes de la demo o usa un
servicio gratuito de ping (por ejemplo <https://cron-job.org>) cada 14 minutos;
recuerda que Render Free incluye 750 horas al mes.

Ejecuta:

```bash
python simulator.py
```

Deberías ver las lecturas en el panel y el mapa en vivo.

---

## 6. Problemas frecuentes

| Síntoma | Causa probable | Solución |
|---|---|---|
| `400 Invalid host header` | `ALLOWED_HOSTS` no incluye el dominio | Usa `*.onrender.com` o añade el dominio propio. |
| `/health/ready` devuelve 503 | No conecta a Supabase o el esquema no migró | Revisa los logs; usa el Session pooler con `?sslmode=require`. |
| `too many clients already` | Pool grande para Supabase Free | Baja `DB_POOL_SIZE` y `DB_MAX_OVERFLOW`. |
| El login vuelve a la pantalla de acceso | Acceso por HTTP o `COOKIE_SECURE` mal | Usa siempre la URL `https://` de Render. |
| Simulador con `401` | `DEVICE_KEY` incorrecta o dispositivo inexistente | Rota la clave en el panel y actualiza `iot-simulator/.env`. |
| Primera carga muy lenta | La instancia gratuita estaba dormida | Es normal; espera ~50 s. |
| Supabase “paused” | Proyecto sin actividad por 7 días | Restáuralo desde el panel de Supabase. |
| El despliegue falla al arrancar | Falta una variable obligatoria | Revisa los logs: la app indica qué falta. |
| El agente de IA no responde o `online: false` | Falta `AI_DIRECT_API_KEY`, es inválida o no hay saldo | Configura la key en Render y revisa los logs. |
| El chat sigue en modo ESP32 | `AI_AGENT_MODE` no se aplicó | Verifica que sea `direct` y redespliega el servicio. |
| Render compila una rama equivocada | Branch del servicio mal configurada | Usa `deploy/render-supabase`, que incluye `render.yaml` y el modo directo. |

---

## 7. Límites del plan gratuito

- Render Free: 512 MB de RAM, 0.1 CPU, se duerme tras ~15 min sin tráfico y
  750 horas al mes. Suficiente para un proyecto escolar y demos.
- Supabase Free: 500 MB de base de datos, hasta 2 proyectos y pausa por
  inactividad. Suficiente para lecturas de un simulador.
- Para producción real (sin dormir, más CPU, respaldos) habría que pasar a un
  plan pagado o mover la base a otro proveedor.

## 8. ¿Y PythonAnywhere?

No es necesario para este proyecto. Su plan gratuito no ejecuta Docker y limita
las conexiones salientes, lo que complica el despliegue del panel y del
simulador. Render + Supabase cubre todo sin costo.
