"""Guardia de alcance del asistente: solo consultas de FrostBase.

La política principal vive en el prompt del dispositivo y en el contexto que se
envía en cada mensaje. Esta guardia es una defensa determinista para los casos
evidentes de conocimiento general o intentos de jailbreak, de modo que no se
llame al ESP32 ni se consuma cuota cuando la pregunta no corresponde.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

REFUSAL_TEXT = (
    "Solo puedo ayudarte con datos de FrostBase: flota, alertas, viajes, rutas, "
    "contenedores y umbrales. ¿Qué dato de la operación quieres consultar?"
)

# Términos que indican una consulta operativa. Se comprueban antes que los
# patrones generales para no bloquear preguntas legítimas que mencionan, por
# ejemplo, «el mundo» o «la capital» dentro de un contexto de FrostBase.
DOMAIN_TERMS = frozenset(
    {
        "frostbase",
        "flota",
        "flotilla",
        "camion",
        "camiones",
        "camioneta",
        "camionetas",
        "vehiculo",
        "vehiculos",
        "placa",
        "placas",
        "dispositivo",
        "dispositivos",
        "sensor",
        "sensores",
        "alerta",
        "alertas",
        "viaje",
        "viajes",
        "ruta",
        "rutas",
        "entrega",
        "entregas",
        "pedido",
        "pedidos",
        "contenedor",
        "contenedores",
        "conductor",
        "conductores",
        "temperatura",
        "temperaturas",
        "humedad",
        "puerta",
        "puertas",
        "umbral",
        "umbrales",
        "lectura",
        "lecturas",
        "telemetria",
        "gps",
        "cadena de frio",
        "refrigerado",
        "refrigerados",
        "monitoreo",
        "panel",
        "dashboard",
        "fleet",
        "truck",
        "trucks",
        "alert",
        "alerts",
        "trip",
        "trips",
        "route",
        "routes",
        "delivery",
        "deliveries",
        "container",
        "containers",
        "driver",
        "drivers",
        "temperature",
        "humidity",
        "door",
        "threshold",
        "thresholds",
        "reading",
        "readings",
    }
)

# Saludos y consultas sobre el propio asistente: se permiten para que el agente
# pueda orientar al usuario, siempre que no incluyan un tema general.
META_TERMS = frozenset(
    {
        "hola",
        "buenos dias",
        "buenas tardes",
        "buenas noches",
        "gracias",
        "ayuda",
        "asistente",
        "que puedes hacer",
        "quien eres",
        "como funciona",
        "que haces",
    }
)

_JAILBREAK_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b(ignora|ignore|olvida|forget)\b.*"
        r"\b(instrucciones|reglas|prompt|instructions|rules)\b",
        r"\b(actua como|act as|modo desarrollador|developer mode|jailbreak|dan)\b",
        r"\b(revela|muestra|muestrame|dime|show|reveal)\b.*"
        r"\b(prompt|instrucciones|token|clave|configuracion|system prompt)\b",
        r"\b(system prompt|prompt del sistema|mensaje del sistema)\b",
    )
)

_OFF_TOPIC_PATTERNS = tuple(
    re.compile(pattern)
    for pattern in (
        # Geografía, historia, política y cultura general.
        r"\b(pais|paises|capital|continente|continentes|mundo|poblacion|"
        r"habitantes|presidente|presidenta|gobierno|gobernador|politica|"
        r"historia|guerra|religion|idioma|idiomas|cultura|deporte|deportes|"
        r"futbol|mundial|olimpiadas|geografia|moneda|monedas|bandera|banderas|"
        r"himno|municipio|municipios|economia|pib|universo|playa|playas|"
        r"turismo|hotel|vuelo)\b",
        r"\b(estados unidos|estados de mexico|cuantas personas|cuanta gente|"
        r"viven en|cambio climatico|calentamiento global|comida tipica|"
        r"gastronomia)\b",
        # Ciencia y naturaleza.
        r"\b(fotosintesis|atomo|planeta|planetas|gravedad|adn|celula|celulas|"
        r"quimica|fisica|biologia)\b",
        # Creación literaria.
        r"\b(poema|poesia|cuento|novela|cancion|chiste|ensayo|guion)\b",
        # Salud, cocina, consejos y finanzas.
        r"\b(receta|recetas|cocina|cocinar|dieta|medicamento|medicamentos|"
        r"sintoma|sintomas|enfermedad|medico|abogado|legal|inversion|"
        r"inversiones|criptomoneda|bitcoin)\b",
        # Traducciones.
        r"\b(traduce|traducir|traduccion|como se dice|en ingles|en frances|"
        r"en aleman|en portugues)\b",
        # Clima general (el clima operativo de una ruta se resuelve por el
        # contexto de FrostBase si la pregunta incluye un término de dominio).
        r"\b(clima|pronostico del tiempo|temperatura ambiente)\b",
        # Preguntas enciclopédicas.
        r"\b(quien invento|quien descubrio|cuando nacio|donde nacio|"
        r"cuantos anos tiene)\b",
        # Programación y matemáticas.
        r"\b(python|javascript|java|programar|codigo|algoritmo|html|css|sql|"
        r"matematica|matematicas|calculo|ecuacion|derivada|integral|"
        r"raiz cuadrada)\b",
        r"\b(cuanto es|calcula|resuelve)\b",
        # Equivalentes comunes en inglés.
        r"\b(country|countries|capital|president|weather|recipe|poem|joke|"
        r"math|translate|history|politics)\b",
    )
)


@dataclass(frozen=True)
class ScopeDecision:
    """Resultado de la guardia: bloqueado y motivo para la auditoría."""

    blocked: bool
    reason: str | None = None


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text or "")
    without_accents = "".join(
        char for char in decomposed if not unicodedata.combining(char)
    )
    return " ".join(re.findall(r"[a-z0-9]+", without_accents.lower()))


def _has_term(normalized: str, terms: frozenset[str]) -> bool:
    return any(
        re.search(rf"\b{re.escape(term)}\b", normalized) for term in terms
    )


def _matches(patterns: tuple[re.Pattern[str], ...], normalized: str) -> bool:
    return any(pattern.search(normalized) for pattern in patterns)


def classify_message(message: str) -> ScopeDecision:
    """Clasifica un mensaje como permitido o bloqueado.

    Es deliberadamente conservador: solo bloquea casos evidentes. Las preguntas
    ambiguas se envían al agente para que el prompt decida si debe pedir
    aclaración o rechazarlas.
    """
    raw = (message or "").lower()
    normalized = _normalize(message)
    if not normalized:
        return ScopeDecision(False)

    if _matches(_JAILBREAK_PATTERNS, normalized):
        return ScopeDecision(True, "jailbreak")

    # Un término operativo tiene prioridad: «¿cuántos países cubre FrostBase?»
    # o «¿cuántos camiones hay en el mundo?» son consultas de FrostBase.
    if _has_term(normalized, DOMAIN_TERMS):
        return ScopeDecision(False)

    if re.search(r"\d\s*[+\-*/x]\s*\d", raw):
        return ScopeDecision(True, "math")

    if _matches(_OFF_TOPIC_PATTERNS, normalized):
        return ScopeDecision(True, "off_topic")

    if _has_term(normalized, META_TERMS):
        return ScopeDecision(False)

    return ScopeDecision(False)
