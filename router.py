#!/usr/bin/env python3
"""
router.py - proxy local de enrutado para OpenCode.

Expone una API compatible con OpenAI en http://127.0.0.1:4000:

    GET  /v1/models            (tambien /models)
    POST /v1/chat/completions  (soporta stream=true)
    GET  /health               (estado de las pausas)

Clasifica cada peticion en "vision", "codigo", "compleja", "rapida" o
"general" consultando primero un modelo barato (gemini-3.5-flash-lite) con
timeout corto. Si ese clasificador no responde, vuelve a las reglas por
keywords, sin bloquear la peticion. Las imagenes se detectan por regla.

Elige el primer modelo disponible y hace fallback dentro de la categoria y
luego en categorias de respaldo. Solo el clasificador tiene timeout corto: si
no responde en 3 s, usa las reglas por keywords.

Proveedores: Gemini (Google AI Studio), NVIDIA NIM, OpenRouter (:free) y
Pollinations (keyless).

Solo libreria estandar de Python.
"""

import hashlib
import json
import os
import re
import signal
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# --------------------------------------------------------------------------
# Configuracion
# --------------------------------------------------------------------------

HOST = os.environ.get("ROUTER_HOST", "127.0.0.1")
PORT = int(os.environ.get("ROUTER_PORT", "4000"))

OPENROUTER_BASE = os.environ.get("ROUTER_OPENROUTER_BASE", "https://openrouter.ai/api/v1")
OPENROUTER_KEY = os.environ.get("ROUTER_OPENROUTER_KEY", "sk-or-v1-TU_CLAVE_DE_OPENROUTER_AQUI")

# Gemini (Google AI Studio) expone una API compatible con OpenAI.
GEMINI_BASE = os.environ.get(
    "ROUTER_GEMINI_BASE",
    "https://generativelanguage.googleapis.com/v1beta/openai",
)
GEMINI_KEY = os.environ.get("ROUTER_GEMINI_KEY", "TU_CLAVE_DE_GOOGLE_AQUI")

# NVIDIA NIM (build.nvidia.com) - OpenAI-compatible
NVIDIA_BASE = os.environ.get(
    "ROUTER_NVIDIA_BASE",
    "https://integrate.api.nvidia.com/v1",
)
NVIDIA_KEY = os.environ.get("ROUTER_NVIDIA_KEY", "nvapi-TU_CLAVE_NVIDIA_AQUI")

# Pollinations (keyless, OpenAI-compatible) - ultimo recurso sin credencial.
POLLINATIONS_BASE = os.environ.get(
    "ROUTER_POLLINATIONS_BASE",
    "https://text.pollinations.ai/openai",
)


def resolve_key_from_opencode(placeholder, integration_id):
    """Si sigue el placeholder, reutiliza la credencial que OpenCode guardo.

    Asi el secreto no se duplica en este archivo. Solo lectura.
    """
    if not placeholder.endswith("AQUI"):
        return placeholder, "env"
    db = os.path.expanduser("~/.local/share/opencode/opencode.db")
    if not os.path.exists(db):
        return placeholder, "env"
    try:
        import sqlite3
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
        try:
            row = con.execute(
                "select value from credential "
                "where integration_id = ? and active = 1 limit 1",
                (integration_id,),
            ).fetchone()
        finally:
            con.close()
        if row and row[0]:
            stored = json.loads(row[0]).get("key")
            if stored:
                return stored, "opencode.db"
    except Exception as exc:
        print(f"No se pudo leer la credencial {integration_id} desde OpenCode: {exc}",
              flush=True)
    return placeholder, "env"


OPENROUTER_KEY, OPENROUTER_KEY_SOURCE = resolve_key_from_opencode(OPENROUTER_KEY, "openrouter")
GEMINI_KEY, GEMINI_KEY_SOURCE = resolve_key_from_opencode(GEMINI_KEY, "google")
NVIDIA_KEY, NVIDIA_KEY_SOURCE = resolve_key_from_opencode(NVIDIA_KEY, "nvidia")

COOLDOWN = int(os.environ.get("ROUTER_COOLDOWN", "300"))  # pausa base
MAX_COOLDOWN = int(os.environ.get("ROUTER_MAX_COOLDOWN", "3600"))
REQUEST_TIMEOUT = int(os.environ.get("ROUTER_TIMEOUT", "300"))

# El unico componente con timeout corto es el clasificador inteligente.
# Los modelos de inferencia usan REQUEST_TIMEOUT completo, sin recortes.
#
# Clasificador inteligente: modelos baratos en cadena, timeout corto y cache.
CLASSIFIER_MODELS = [
    os.environ.get("ROUTER_CLASSIFIER_MODEL", "google/gemini-3.5-flash-lite"),
    os.environ.get("ROUTER_CLASSIFIER_FALLBACK",
                   "nvidia/nvidia/nemotron-3.5-bolt-e4b"),
]
CLASSIFIER_TIMEOUT = float(os.environ.get("ROUTER_CLASSIFIER_TIMEOUT", "3"))
CLASSIFIER_CACHE_TTL = int(os.environ.get("ROUTER_CLASSIFIER_CACHE_TTL", "3600"))

# Log con rotacion propia (no depende de logrotate ni del journal).
# Por defecto, junto al propio script para que la carpeta sea autocontenida.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
LOG_PATH = os.environ.get("ROUTER_LOG", os.path.join(BASE_DIR, "router.log"))
LOG_MAX_BYTES = int(os.environ.get("ROUTER_LOG_MAX_BYTES", str(5 * 1024 * 1024)))
LOG_BACKUPS = max(1, int(os.environ.get("ROUTER_LOG_BACKUPS", "2")))

# Estado persistente: pausas, estadisticas y modelos sin soporte de tools.
STATE_PATH = os.environ.get(
    "ROUTER_STATE",
    os.path.join(BASE_DIR, "router-state.json"),
)

# Si todos los modelos estan en pausa, esperar como maximo esto y probar uno.
MAX_PAUSE_WAIT = int(os.environ.get("ROUTER_MAX_PAUSE_WAIT", "10"))

# Tamano maximo del cuerpo de una peticion (50 MB por defecto). Las capturas
# de Figma en base64 y el historial completo superan los 10 MB con facilidad.
MAX_PAYLOAD_BYTES = int(os.environ.get("ROUTER_MAX_PAYLOAD_BYTES",
                                       str(50 * 1024 * 1024)))

# Limite de cuerpo por proveedor (bytes). Medidos o documentados:
# Google 100 MB, NVIDIA ~25 MB, OpenRouter >=50 MB, Pollinations 16k chars.
# Si el cuerpo no cabe en un proveedor, el router prueba el siguiente en vez
# de enviarlo y comerse un 413.
PROVIDER_MAX_PAYLOAD = {
    "google": int(os.environ.get("ROUTER_MAX_PAYLOAD_GOOGLE",
                                 str(100 * 1024 * 1024))),
    "nvidia": int(os.environ.get("ROUTER_MAX_PAYLOAD_NVIDIA",
                                 str(25 * 1024 * 1024))),
    "openrouter": int(os.environ.get("ROUTER_MAX_PAYLOAD_OPENROUTER",
                                     str(50 * 1024 * 1024))),
    "pollinations": int(os.environ.get("ROUTER_MAX_PAYLOAD_POLLINATIONS",
                                       "16000")),
}

# Segundos que se esperan a las peticiones en curso al apagar (SIGTERM).
SHUTDOWN_GRACE = int(os.environ.get("ROUTER_SHUTDOWN_GRACE", "30"))

# Apagado ordenado: el handler de la senal para de aceptar y espera.
_SHUTTING_DOWN = threading.Event()
_ACTIVE_COUNT = 0
_ACTIVE_COND = threading.Condition()


def begin_request():
    global _ACTIVE_COUNT
    with _ACTIVE_COND:
        _ACTIVE_COUNT += 1


def end_request():
    global _ACTIVE_COUNT
    with _ACTIVE_COND:
        _ACTIVE_COUNT -= 1
        _ACTIVE_COND.notify_all()


def active_requests():
    with _ACTIVE_COND:
        return _ACTIVE_COUNT

# Limite de peticiones simultaneas por proveedor (protege los free tiers).
PROVIDER_CONCURRENCY = {
    "google": int(os.environ.get("ROUTER_CONCURRENCY_GOOGLE", "4")),
    "nvidia": int(os.environ.get("ROUTER_CONCURRENCY_NVIDIA", "2")),
    "openrouter": int(os.environ.get("ROUTER_CONCURRENCY_OPENROUTER", "2")),
    "pollinations": int(os.environ.get("ROUTER_CONCURRENCY_POLLINATIONS", "1")),
}
PROVIDER_ACQUIRE_TIMEOUT = int(
    os.environ.get("ROUTER_PROVIDER_ACQUIRE_TIMEOUT", "60")
)
_PROVIDER_SEMS = {
    kind: threading.BoundedSemaphore(max(1, limit))
    for kind, limit in PROVIDER_CONCURRENCY.items()
}

# Patrones con limites de palabra: evitan falsos positivos como "api" dentro
# de "rapido" o "funcion" dentro de "funcionan".
COMPLEJA_RE = re.compile("|".join((
    r"\barquitectura\b", r"\barchitecture\b",
    r"\bplan(?:es|ificar|ificacion|ificación)?\b",
    r"\brefactor(?:izar|izacion|ización)?\b",
    r"\berror(?:es)?\b", r"\bbugs?\b",
    r"\boptimiza(?:r|cion|ción)?\b",
    r"\banaliza(?:r|sis|mos)?\b", r"\banálisis\b",
    r"\bdiseña(?:r|do|mos)?\b",
    r"\bdepura(?:r|cion|ción)?\b", r"\bdebug\b", r"\bfix\b",
)))

# IDs verificados contra cada API. Orden = mejor a peor segun Artificial
# Analysis Intelligence Index v5.0.2 (nov 2026). Indice entre parentesis:
# Kimi 47, Gemini 3.8 31, Ernie 5.5 31, GLM 5.3 Flash 28,
# Nemotron Super VL 14, Nemotron Ultra 12, Gemini 3.5 Lite 12,
# Lightning 6, Gemma 4 4. Bolt, Nano Omni y openai-fast no estan puntuados.
# GLM tarda ~100 s y Gemma ~27 s en el primer token: van al final de general
# pese a su indice, para no bloquear la cadena. Kimi se midio en ~5 s.
ROUTES = {
    "vision": [
        "google/gemini-3.8-flash",                        # 31, multimodal
        "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b",  # 14, vision
        "google/gemini-3.5-flash-lite",                   # 12, multimodal
        "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
        "openrouter/nvidia/nemotron-3.5-super-vl:free",
    ],
    "codigo": [
        "nvidia/moonshotai/kimi-k3.1-pro",                # 47, ~5 s medido
        "google/gemini-3.8-flash",                        # 31
        "openrouter/baidu/ernie-5.5-flash-preview:free",  # 31
        "nvidia/nvidia/nemotron-3-ultra-550b-a55b",       # 12
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",   # 6
        "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
    ],
    "compleja": [
        "nvidia/moonshotai/kimi-k3.1-pro",                # 47
        "google/gemini-3.8-flash",                        # 31
        "openrouter/baidu/ernie-5.5-flash-preview:free",  # 31
        "nvidia/nvidia/nemotron-3-ultra-550b-a55b",       # 12
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",   # 6
        "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free",
    ],
    "rapida": [
        "google/gemini-3.5-flash-lite",                   # 12, ~1.2 s
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",   # 6
        "nvidia/nvidia/nemotron-3.5-bolt-e4b",            # 4B, latencia minima
        "openrouter/google/gemma-4-26b-a4b-it:free",      # 4
        "pollinations/openai-fast",                       # keyless
    ],
    "general": [
        "nvidia/moonshotai/kimi-k3.1-pro",                # 47
        "google/gemini-3.8-flash",                        # 31
        "openrouter/baidu/ernie-5.5-flash-preview:free",  # 31
        "nvidia/nvidia/nemotron-3-ultra-550b-a55b",       # 12
        "google/gemini-3.5-flash-lite",                   # 12
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",   # 6
        "nvidia/z-ai/glm-5.3-flash",                      # 28, pero ~100 s
        "openrouter/google/gemma-4-31b-it:free",          # 4, ~27 s
        "pollinations/openai-fast",                       # keyless
    ],
}

# Modelos que pueden ver imagenes.
VISION_MODELS = set(ROUTES["vision"])

# Cadena de respaldo si todos los modelos de la categoria elegida fallan.
# Para vision solo se reutilizan modelos multimodales de Google.
FALLBACK_ORDER = {
    "vision": ("vision", "general"),
    "codigo": ("codigo", "compleja", "general"),
    "compleja": ("compleja", "codigo", "general"),
    "rapida": ("rapida", "general", "codigo"),
    "general": ("general", "codigo", "rapida"),
}

CATEGORIES = ("vision", "codigo", "compleja", "rapida", "general")

# Ventana de contexto (entrada + salida) de cada modelo, verificada contra las
# APIs en noviembre de 2026. Los desconocidos usan el minimo comun conocido:
# es preferible omitir un modelo que mandarle una peticion que va a rechazar.
DEFAULT_CONTEXT_LIMIT = 131072
CONTEXT_LIMITS = {
    "google/gemini-3.8-flash": 1048576,
    "google/gemini-3.5-flash": 1048576,
    "google/gemini-3.5-flash-lite": 1048576,
    "nvidia/nvidia/nemotron-3-ultra-550b-a55b": 262144,
    "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b": 1048576,
    "nvidia/nvidia/nemotron-3.5-bolt-e4b": 131072,
    "nvidia/moonshotai/kimi-k3.1-pro": 1048576,
    "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b": 1048576,
    "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning": 256000,
    "nvidia/z-ai/glm-5.3-flash": 1048576,
    "openrouter/nvidia/nemotron-3.5-super-vl:free": 1000000,
    "openrouter/nvidia/nemotron-3-ultra-550b-a55b:free": 1000000,
    "openrouter/baidu/ernie-5.5-flash-preview:free": 1024000,
    "openrouter/google/gemma-4-26b-a4b-it:free": 262144,
    "openrouter/google/gemma-4-31b-it:free": 262144,
    "pollinations/openai-fast": 131072,
}

# Marcadores con los que los proveedores avisan de que la peticion no cabe.
# No son fallos del modelo: pausarlo seria castigar a uno sano.
CONTEXT_ERROR_MARKERS = (
    "context_length_exceeded",
    "context length",
    "context window",
    "maximum context",
    "too many tokens",
    "prompt is too long",
    "input is too long",
    "maximum number of tokens",
    "token limit exceeded",
)


def context_limit(model):
    """Ventana de contexto del modelo en tokens (conservadora si no se sabe)."""
    return CONTEXT_LIMITS.get(model, DEFAULT_CONTEXT_LIMIT)


def _content_tokens(content):
    """Estimacion de tokens de un content de mensaje."""
    if isinstance(content, str):
        return max(1, len(content) // 3)
    if not isinstance(content, list):
        return 0
    total = 0
    for part in content:
        if not isinstance(part, dict):
            continue
        kind = part.get("type")
        if kind == "text":
            total += max(1, len(part.get("text") or "") // 3)
        elif kind in ("image_url", "image", "input_image"):
            total += 1600
        elif kind in ("input_audio", "audio"):
            total += 1000
        else:
            total += 16
    return total


def estimate_tokens(payload):
    """Estimacion conservadora de entrada + salida de una peticion.

    Usa ~3 caracteres por token (espanol y JSON), 1600 por imagen y suma el
    presupuesto de salida completo. No busca exactitud: solo evitar mandar la
    peticion a un modelo cuya ventana es claramente menor.
    """
    total = 0
    for msg in payload.get("messages") or []:
        if not isinstance(msg, dict):
            continue
        total += 8  # rol, separadores y formato
        total += _content_tokens(msg.get("content"))
        for tc in msg.get("tool_calls") or []:
            fn = (tc or {}).get("function") or {}
            total += len(fn.get("name") or "") // 3
            total += len(fn.get("arguments") or "") // 3
    if payload.get("tools"):
        try:
            total += len(json.dumps(payload["tools"])) // 3
        except (TypeError, ValueError):
            total += 2048
    salida = token_budget(payload, token_key(payload))
    if salida is None:
        salida = 4096
    elif salida < 0:
        salida = 8192  # ilimitado: reserva prudente
    # Los modelos que razonan reciben al menos REASONING_MIN_TOKENS; la
    # estimacion debe reservarlos aunque el cliente pida menos.
    salida = max(salida, REASONING_MIN_TOKENS)
    total += salida
    return int(total * 1.08) + 32


def is_context_error(status, detail):
    """True si el upstream rechazo la peticion por tamano, no por fallo."""
    if status not in (400, 413, 422):
        return False
    low = (detail or "").lower()
    return any(marker in low for marker in CONTEXT_ERROR_MARKERS)

# Modelos que gastan parte del presupuesto en razonamiento oculto
# (reasoning_content). Con un max_tokens bajo terminan sin texto visible.
REASONING_MODELS = {
    "nvidia/moonshotai/kimi-k3.1-pro",
    "nvidia/nvidia/nemotron-3-nano-omni-30b-a3b-reasoning",
}
REASONING_MIN_TOKENS = int(
    os.environ.get("ROUTER_REASONING_MIN_TOKENS", "2048"))

# El cliente puede pedir un alias con "model": "<alias>" para saltarse el
# clasificador. La cadena solo avanza si el preferido falla o esta en pausa.
FORCED_CHAINS = {
    "kimi": ("codigo", (
        "nvidia/moonshotai/kimi-k3.1-pro",                # 47, ~5 s medido
        "google/gemini-3.8-flash",                        # 31
        "openrouter/baidu/ernie-5.5-flash-preview:free",  # 31
        "nvidia/nvidia/nemotron-3-ultra-550b-a55b",       # 12
    )),
    "nemotron": ("codigo", (
        "nvidia/nvidia/nemotron-3-ultra-550b-a55b",
        "nvidia/nvidia/nemotron-3.5-lightning-30b-a3b",
        "google/gemini-3.8-flash",
    )),
    "gemini": ("general", (
        "google/gemini-3.8-flash",
        "google/gemini-3.5-flash-lite",
    )),
    "glm": ("general", (
        "nvidia/z-ai/glm-5.3-flash",                      # 1M contexto, lento
        "google/gemini-3.8-flash",
        "google/gemini-3.5-flash-lite",
    )),
}

# modelo -> epoch hasta el que esta en pausa
EN_PAUSA = {}
_PAUSA_LOCK = threading.Lock()

# Modelos que rechazaron peticiones con "tools": se omiten si hay tools.
TOOL_INCAPABLE = set()
_TOOL_LOCK = threading.Lock()


def candidate_models(category, has_tools=False):
    """Modelos a intentar: la categoria elegida y luego sus respaldos."""
    seen = set()
    chain = []
    with _TOOL_LOCK:
        incapable = set(TOOL_INCAPABLE) if has_tools else set()
    for cat in FALLBACK_ORDER.get(category, (category,)):
        for model in ROUTES.get(cat, ()):
            if category == "vision" and cat != "vision" \
                    and not model.startswith("google/"):
                continue
            if model in seen or model in incapable:
                continue
            seen.add(model)
            chain.append((model, cat))
    return chain


def _forced_chain(models, category, has_tools):
    with _TOOL_LOCK:
        incapable = set(TOOL_INCAPABLE) if has_tools else set()
    return [(model, category) for model in models if model not in incapable]


def _with_vision(chain, has_tools):
    """Prefiere los visuales de la cadena y completa con la ruta de vision."""
    visual = [(m, c) for m, c in chain if m in VISION_MODELS]
    seen = {m for m, _ in visual}
    visual += [(m, c) for m, c in candidate_models("vision", has_tools)
               if m not in seen]
    return visual


def resolve_requested(requested, has_tools=False, vision_needed=False):
    """Interpreta el campo "model" de la peticion.

    Devuelve None para "auto" (clasificar), ("categoria", cat, cadena) si el
    cliente pidio una categoria o un alias, ("modelo", cat, cadena) si pidio
    un modelo exacto, o "desconocido".
    """
    if not isinstance(requested, str):
        requested = ""
    req = (requested or "auto").strip()
    if req.lower().startswith("force/"):
        req = req[len("force/"):]
    if req.lower().startswith("mi-router/"):
        req = req[len("mi-router/"):]
    low = req.lower()
    if low in ("", "auto"):
        return None
    kind = "categoria"
    if low in FORCED_CHAINS:
        category, models = FORCED_CHAINS[low]
        chain = _forced_chain(models, category, has_tools)
    elif low in CATEGORIES:
        category = low
        chain = candidate_models(low, has_tools)
    else:
        kind = "modelo"
        for cat, models in ROUTES.items():
            if req in models:
                category = cat
                chain = _forced_chain([req], cat, has_tools)
                break
        else:
            return "desconocido"
    if vision_needed:
        category = "vision"
        chain = _with_vision(chain, has_tools)
    return kind, category, chain


# --------------------------------------------------------------------------
# Utilidades
# --------------------------------------------------------------------------

_LOG_LOCK = threading.Lock()


def _write_log(line):
    with _LOG_LOCK:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) >= LOG_MAX_BYTES:
            for i in range(LOG_BACKUPS - 1, 0, -1):
                src = f"{LOG_PATH}.{i}"
                dst = f"{LOG_PATH}.{i + 1}"
                if os.path.exists(src):
                    os.replace(src, dst)
            os.replace(LOG_PATH, f"{LOG_PATH}.1")
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def log(msg):
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        _write_log(line)
    except Exception:
        pass


def paused_remaining(model):
    """Segundos que le quedan de pausa a un modelo (0 si esta libre)."""
    with _PAUSA_LOCK:
        until = EN_PAUSA.get(model)
        if until is None:
            return 0
        left = until - time.time()
        if left <= 0:
            EN_PAUSA.pop(model, None)
            return 0
        return int(left)


def set_pause(model, reason, seconds=None):
    seconds = COOLDOWN if seconds is None else int(seconds)
    with _PAUSA_LOCK:
        EN_PAUSA[model] = time.time() + seconds
    log(f"PAUSA {model} durante {seconds}s -> {reason}")
    save_state()


def retry_hint_seconds(headers, body):
    """Segundos de espera que pide el proveedor (Retry-After / retryDelay).

    Google free tier responde 429 con 'retryDelay: 15s' o 'Please retry in 15s';
    OpenRouter usa la cabecera Retry-After. Se respeta el valor exacto.
    """
    value = headers.get("Retry-After") if headers else None
    if value:
        try:
            return float(value)
        except ValueError:
            pass
        # Algunos proveedores mandan una fecha HTTP en vez de segundos.
        try:
            when = parsedate_to_datetime(value)
            if when.tzinfo is None:
                when = when.replace(tzinfo=timezone.utc)
            return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())
        except Exception:
            pass
    if body:
        match = re.search(r'"retryDelay"\s*:\s*"?(\d+(?:\.\d+)?)s', body)
        if not match:
            match = re.search(r"retry (?:in|after) (\d+(?:\.\d+)?)s",
                              body, re.IGNORECASE)
        if match:
            return float(match.group(1))
    return None


def pause_seconds_for(status, headers, body):
    """Cuanto pausar un modelo segun el tipo de error.

    400/422 suelen ser del payload (p. ej. una imagen enviada a un modelo de
    texto): pausa corta para no castigar al modelo. 401/403/404 = clave o
    modelo invalido: una hora. 429/402 respetan el retry que pida el
    proveedor. 5xx y timeouts usan la pausa base.
    """
    if status in (400, 413, 422):
        return 30
    if status in (401, 403, 404):
        return 3600
    hint = retry_hint_seconds(headers, body)
    if hint is not None:
        return int(max(5, min(hint, MAX_COOLDOWN)))
    if status in (402, 429):
        return 60
    return COOLDOWN


STATS = {}
_STATS_LOCK = threading.Lock()


def record_stat(model, ok, seconds, error=None):
    with _STATS_LOCK:
        item = STATS.setdefault(model, {
            "ok": 0, "fail": 0, "total_s": 0.0,
            "last_ok": None, "last_error": None,
        })
        if ok:
            item["ok"] += 1
            item["total_s"] += seconds
            item["last_ok"] = time.time()
        else:
            item["fail"] += 1
            item["last_error"] = (error or "")[:160]
    save_state()


def stats_snapshot():
    with _STATS_LOCK:
        out = {}
        for model, s in STATS.items():
            out[model] = {
                "ok": s["ok"],
                "fail": s["fail"],
                "avg_ok_s": round(s["total_s"] / s["ok"], 2) if s["ok"] else None,
                "last_ok": (time.strftime("%H:%M:%S", time.localtime(s["last_ok"]))
                            if s["last_ok"] else None),
                "last_error": s["last_error"],
            }
        return out


def models_list():
    """Modelos reales del router con categoria y capacidades."""
    now = int(time.time())
    with _TOOL_LOCK:
        incapable = set(TOOL_INCAPABLE)
    categories = {}
    for cat, models in ROUTES.items():
        for model in models:
            categories.setdefault(model, set()).add(cat)
    entries = [{
        "id": "auto",
        "object": "model",
        "created": now,
        "owned_by": "mi-router",
        "categories": ["auto"],
        "capabilities": {"vision": True, "tools": True},
        "context": max(context_limit(m) for models in ROUTES.values()
                       for m in models),
        "max_payload_bytes": MAX_PAYLOAD_BYTES,
        "paused_seconds": 0,
    }]
    for alias, (cat, models) in FORCED_CHAINS.items():
        entries.append({
            "id": alias,
            "object": "model",
            "created": now,
            "owned_by": "mi-router",
            "categories": [cat],
            "capabilities": {"vision": cat == "vision", "tools": True},
            "target": models[0],
            "context": context_limit(models[0]),
            "max_payload_bytes": provider_payload_limit(models[0]),
            "paused_seconds": paused_remaining(models[0]),
        })
    for model, cats in categories.items():
        entries.append({
            "id": model,
            "object": "model",
            "created": now,
            "owned_by": split_model(model)[2] or model.split("/")[0],
            "categories": sorted(cats),
            "capabilities": {
                "vision": "vision" in cats,
                "tools": model not in incapable,
            },
            "context": context_limit(model),
            "max_payload_bytes": provider_payload_limit(model),
            "paused_seconds": paused_remaining(model),
        })
    return entries


_STATE_LOCK = threading.Lock()


def load_state():
    """Restaura pausas, estadisticas y modelos sin tools desde el JSON."""
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return
    except Exception as exc:
        log(f"Estado no cargado ({type(exc).__name__}: {exc})")
        return
    now = time.time()
    with _PAUSA_LOCK:
        for model, until in (data.get("paused") or {}).items():
            if isinstance(until, (int, float)) and until > now:
                EN_PAUSA[model] = until
    with _STATS_LOCK:
        for model, item in (data.get("stats") or {}).items():
            if not isinstance(item, dict):
                continue
            STATS[model] = {
                "ok": int(item.get("ok", 0)),
                "fail": int(item.get("fail", 0)),
                "total_s": float(item.get("total_s", 0.0)),
                "last_ok": item.get("last_ok"),
                "last_error": item.get("last_error"),
            }
    with _TOOL_LOCK:
        tools = data.get("tool_incapable")
        if isinstance(tools, list):
            TOOL_INCAPABLE.update(tools)
    log(f"Estado restaurado: {len(EN_PAUSA)} en pausa, "
        f"{len(STATS)} con estadisticas, {len(TOOL_INCAPABLE)} sin tools")


def save_state():
    """Guarda el estado de forma atomica. Nunca interrumpe una peticion."""
    now = time.time()
    with _PAUSA_LOCK:
        paused = {m: until for m, until in EN_PAUSA.items() if until > now}
    with _STATS_LOCK:
        stats = json.loads(json.dumps(STATS))
    with _TOOL_LOCK:
        tools = sorted(TOOL_INCAPABLE)
    data = {"paused": paused, "stats": stats, "tool_incapable": tools}
    with _STATE_LOCK:
        tmp = f"{STATE_PATH}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(data, fh, ensure_ascii=False)
            os.replace(tmp, STATE_PATH)
        except Exception as exc:
            log(f"No se pudo guardar estado: {exc}")


def mark_tool_incapable(model, detail):
    """Recuerda que un modelo rechazo 'tools' para no reintentarlo."""
    with _TOOL_LOCK:
        if model in TOOL_INCAPABLE:
            return
        TOOL_INCAPABLE.add(model)
    log(f"SIN TOOLS {model}: {detail[:140]}")
    save_state()


def empty_length_response(raw):
    """True si la respuesta vino vacia por quedarse sin max_tokens."""
    try:
        obj = json.loads(raw)
    except Exception:
        return False
    choices = obj.get("choices") or []
    if not choices:
        return False
    choice = choices[0]
    content = (choice.get("message") or {}).get("content")
    return not content and choice.get("finish_reason") == "length"


def token_key(payload):
    """Nombre del campo de presupuesto que uso el cliente."""
    return ("max_completion_tokens" if "max_completion_tokens" in payload
            else "max_tokens")


def token_budget(payload, key):
    """Presupuesto numerico del cliente, o None si no lo mando."""
    raw = payload.get(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def reasoning_payload(payload, model):
    """Copia con presupuesto suficiente si el modelo razona.

    Kimi y los Nemotron de razonamiento gastan cientos de tokens pensando
    antes de escribir; con 120 se quedan sin texto visible.
    """
    if model not in REASONING_MODELS or REASONING_MIN_TOKENS <= 0:
        return payload
    key = token_key(payload)
    actual = token_budget(payload, key)
    if actual is None or actual < 0 or actual >= REASONING_MIN_TOKENS:
        return payload
    fixed = dict(payload)
    fixed[key] = REASONING_MIN_TOKENS
    log(f"MAX_TOKENS {model}: {actual} -> {REASONING_MIN_TOKENS} (razona)")
    return fixed


def upstream_payload_for(payload, model):
    """Cuerpo para un modelo concreto: sin imagenes si el modelo no ve.

    OpenCode reenvia el historial completo en cada turno, incluida la imagen
    de un mensaje anterior. Mandarsela a un modelo de texto hace que el
    proveedor rechace la peticion entera ("multimodal processing is not
    enabled", "No endpoints found that support image input"). Se omite solo
    la imagen; el texto de la conversacion se conserva.
    """
    body = reasoning_payload(payload, model)
    if model in VISION_MODELS:
        return body
    messages = body.get("messages")
    if not has_image(messages):
        return body
    body = dict(body)
    body["messages"] = strip_images(messages)
    log(f"IMAGEN omitida para {model} (modelo sin vision)")
    return body


def extract_text(messages):
    parts = []
    for msg in messages or []:
        if not isinstance(msg, dict):
            continue
        content = msg.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif isinstance(content, list):
            for part in content:
                if isinstance(part, dict) and part.get("type") == "text":
                    parts.append(part.get("text") or "")
    return "\n".join(parts)


def extract_user_text(messages):
    """Texto escrito por la persona, sin el prompt de sistema/plantilla.

    Contarlo todo haria que cualquier peticion de OpenCode superase el umbral
    y la categoria "general" nunca se usaria.
    """
    user_messages = [m for m in (messages or []) if m.get("role") == "user"]
    text = extract_text(user_messages)
    return text if text.strip() else extract_text(messages)


def message_has_image(msg):
    if not isinstance(msg, dict):
        return False
    content = msg.get("content")
    if isinstance(content, list):
        for part in content:
            if isinstance(part, dict) and part.get("type") in (
                    "image_url", "image", "input_image"):
                return True
    return False


def has_image(messages):
    return any(message_has_image(msg) for msg in messages or [])


def strip_images(messages):
    """Copia de los mensajes sin imagenes, para modelos que no ven."""
    clean = []
    for msg in messages or []:
        if not isinstance(msg, dict) or not message_has_image(msg):
            clean.append(msg)
            continue
        content = msg.get("content")
        parts = [part for part in content
                 if not (isinstance(part, dict)
                         and part.get("type") in ("image_url", "image",
                                                  "input_image"))]
        if not parts:
            parts = [{"type": "text", "text": "[imagen omitida]"}]
        copy = dict(msg)
        copy["content"] = parts
        clean.append(copy)
    return clean


def latest_user_message(messages):
    for msg in reversed(messages or []):
        if isinstance(msg, dict) and msg.get("role") == "user":
            return msg
    return None


# Palabras que indican que se pregunta por una imagen ya enviada.
IMAGE_WORDS_RE = re.compile("|".join((
    r"\bim[áa]gen(?:es)?\b", r"\bfotos?\b", r"\bcapturas?\b",
    r"\bpantalla\b", r"\bscreenshots?\b", r"\badjunt[oa]\b",
    r"\bmira\b", r"\bobserva\b", r"\bqué ves\b", r"\bque ves\b",
    r"\bse ve(?:n)?\b", r"\bcolou?r(?:es)?\b",
)), re.IGNORECASE)


def needs_vision(messages):
    """Vision si la ultima entrada trae imagen o se pregunta por una anterior.

    Mirar solo la ultima entrada evita que una sesion quede atrapada en vision
    para siempre despues de la primera imagen.
    """
    messages = messages or []
    if not messages:
        return False
    if message_has_image(messages[-1]):
        return True
    last_user = latest_user_message(messages)
    if last_user and has_image(messages):
        return bool(IMAGE_WORDS_RE.search(extract_text([last_user])))
    return False


CODIGO_RE = re.compile("|".join((
    r"\bcodigos?\b", r"\bcódigos?\b", r"\bcode\b",
    r"\bpython\b", r"\bjavascript\b", r"\btypescript\b",
    r"\bsql\b", r"\bhtml\b", r"\bcss\b", r"\bregex\b",
    r"\bscripts?\b", r"\bfuncion(?:es)?\b", r"\bfunción(?:es)?\b",
    r"\bclase\b", r"\bapi\b", r"\bcompila(?:r|cion|ción)?\b",
    r"\bnpm\b", r"\bgit\b", r"\bbash\b",
    r"\bprograma(?:s|cion|ción)?\b",
    r"\bbugs?\b", r"\bdepura(?:r|cion|ción)?\b", r"\bdebug\b",
    r"\barregla(?:r)?\b", r"\btraceback\b", r"\bstacktrace\b",
)))


def classify_rules(messages):
    """Clasificacion determinista. None cuando el caso es ambiguo."""
    if needs_vision(messages):
        return "vision"
    text = extract_user_text(messages)
    lowered = text.lower()
    if CODIGO_RE.search(lowered):
        return "codigo"
    if len(text) > 2500 or COMPLEJA_RE.search(lowered):
        return "compleja"
    if len(text) < 150:
        return "rapida"
    return None


CLASSIFIER_PROMPT = (
    "Clasifica la peticion para elegir modelo. Responde SOLO con una palabra: "
    "codigo, compleja, rapida o general.\n"
    "- codigo: escribir, corregir, explicar o depurar codigo/programacion.\n"
    "- compleja: arquitectura, analisis, planificacion o razonamiento largo.\n"
    "- rapida: saludo, dato simple, traduccion o pregunta de una linea.\n"
    "- general: conversacion o redaccion normal."
)

_CLASS_CACHE = {}
_CACHE_LOCK = threading.Lock()
_LLM_BLOCK_UNTIL = 0.0


def _cache_get(key):
    with _CACHE_LOCK:
        item = _CLASS_CACHE.get(key)
        if not item:
            return None
        category, ts = item
        if time.time() - ts > CLASSIFIER_CACHE_TTL:
            _CLASS_CACHE.pop(key, None)
            return None
        return category


def _cache_put(key, category):
    with _CACHE_LOCK:
        if len(_CLASS_CACHE) >= 512:
            oldest = min(_CLASS_CACHE, key=lambda k: _CLASS_CACHE[k][1])
            _CLASS_CACHE.pop(oldest, None)
        _CLASS_CACHE[key] = (category, time.time())


def _parse_classification(content):
    """Convierte la respuesta del clasificador en una categoria."""
    # Tolerante a truncamientos ("comple", "codi", "gener"...).
    match = re.search(
        r"\b(codig\w*|códig\w*|complej?\w*|rapid\w*|rápid\w*|general\w*)",
        (content or "").lower(),
    )
    if not match:
        raise ValueError(f"respuesta no reconocida: {(content or '')[:60]!r}")
    word = match.group(1)
    if word.startswith(("codig", "códig")):
        return "codigo"
    if word.startswith("comple"):
        return "compleja"
    if word.startswith(("rapid", "rápid")):
        return "rapida"
    return "general"


def classify_with_llm(text):
    """Prueba los clasificadores en orden. None si todos fallan o tardan."""
    global _LLM_BLOCK_UNTIL
    if time.time() < _LLM_BLOCK_UNTIL:
        return None
    payload = {
        "messages": [
            {"role": "system", "content": CLASSIFIER_PROMPT},
            {"role": "user", "content": text[:1500]},
        ],
        "max_tokens": 32,
        "temperature": 0,
    }
    errors = []
    for model in CLASSIFIER_MODELS:
        left = paused_remaining(model)
        if left:
            log(f"CLASIFICADOR {model} en pausa ({left}s), salto")
            continue
        started = time.time()
        try:
            resp = upstream_call(model, payload, CLASSIFIER_TIMEOUT)
            obj = json.loads(resp.read())
            content = (obj.get("choices", [{}])[0]
                       .get("message", {}).get("content") or "")
            category = _parse_classification(content)
            log(f"CLASIFICADOR {model} -> {category} "
                f"({time.time() - started:.2f}s)")
            return category
        except ValueError as exc:
            # Respondio algo que no es una categoria (o JSON roto): el modelo
            # sigue siendo valido para inferencia, no se pausa.
            errors.append(f"{model}: {exc}")
            log(f"CLASIFICADOR {model} respuesta invalida: {exc}")
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read()[:400].decode("utf-8", "replace")
            except Exception:
                pass
            wait = pause_seconds_for(exc.code, exc.headers, detail)
            if wait > 0:
                set_pause(model, f"clasificador HTTP {exc.code}: {detail[:120]}",
                          wait)
            errors.append(f"{model}: HTTP {exc.code}")
            log(f"CLASIFICADOR {model} fallo (HTTP {exc.code}: {detail[:120]})")
        except Exception as exc:
            set_pause(model, f"clasificador {type(exc).__name__}: {exc}", 60)
            errors.append(f"{model}: {type(exc).__name__}: {exc}")
            log(f"CLASIFICADOR {model} fallo ({type(exc).__name__}: {exc})")
    _LLM_BLOCK_UNTIL = time.time() + 60
    log("CLASIFICADOR LLM no disponible ("
        + "; ".join(errors)[:240] + "); uso reglas por codigo")
    return None


def classify(messages):
    """Devuelve (categoria, fuente). LLM primero; keywords como respaldo."""
    if needs_vision(messages):
        return "vision", "regla"
    text = extract_user_text(messages)
    if not text.strip():
        return "rapida", "heuristica"
    key = hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
    cached = _cache_get(key)
    if cached:
        return cached, "cache"
    smart = classify_with_llm(text)
    if smart:
        _cache_put(key, smart)
        return smart, "llm"
    base = classify_rules(messages)
    if base:
        return base, "regla"
    return "general", "heuristica"


def split_model(model):
    """'google/x' -> Gemini; 'openrouter/y' -> OpenRouter; 'nvidia/z' -> NVIDIA NIM."""
    if model.startswith("google/"):
        return GEMINI_BASE, model[len("google/"):], "google"
    if model.startswith("openrouter/"):
        return OPENROUTER_BASE, model[len("openrouter/"):], "openrouter"
    if model.startswith("nvidia/"):
        return NVIDIA_BASE, model[len("nvidia/"):], "nvidia"
    if model.startswith("pollinations/"):
        return POLLINATIONS_BASE, model[len("pollinations/"):], "pollinations"
    raise ValueError(f"Modelo sin proveedor conocido: {model}")


def provider_payload_limit(model):
    """Mayor cuerpo que acepta el proveedor de ese modelo (sin pasar el router)."""
    try:
        kind = split_model(model)[2]
    except ValueError:
        return MAX_PAYLOAD_BYTES
    return min(MAX_PAYLOAD_BYTES,
               PROVIDER_MAX_PAYLOAD.get(kind, MAX_PAYLOAD_BYTES))


def upstream_headers(kind):
    if kind == "pollinations":
        # Sin API key; solo el tipo de contenido.
        return {"Content-Type": "application/json"}
    if kind == "google":
        return {
            "Authorization": f"Bearer {GEMINI_KEY}",
            "Content-Type": "application/json",
        }
    if kind == "nvidia":
        return {
            "Authorization": f"Bearer {NVIDIA_KEY}",
            "Content-Type": "application/json",
        }
    return {
        "Authorization": f"Bearer {OPENROUTER_KEY}",
        "Content-Type": "application/json",
        "HTTP-Referer": "http://localhost:4000",
        "X-Title": "OpenCode Local Router",
    }


def upstream_call(model, payload, timeout=None):
    base, upstream_model, kind = split_model(model)
    body = dict(payload)
    body["model"] = upstream_model
    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=data,
        headers=upstream_headers(kind),
        method="POST",
    )
    return urllib.request.urlopen(req, timeout=timeout or REQUEST_TIMEOUT)


def looks_like_error(raw):
    """Devuelve el mensaje de error si el cuerpo es un JSON de error."""
    if not raw:
        return None
    head = raw.lstrip()[:1]
    if head != b"{":
        return None
    try:
        obj = json.loads(raw)
    except Exception:
        return None
    if isinstance(obj, dict) and obj.get("error"):
        err = obj["error"]
        if isinstance(err, dict):
            return err.get("message") or json.dumps(err)
        return str(err)
    return None


# --------------------------------------------------------------------------
# Handler HTTP
# --------------------------------------------------------------------------

class RouterHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "OpenCodeLocalRouter/1.0"

    # Silenciamos el log por defecto de BaseHTTPRequestHandler
    def log_message(self, fmt, *args):
        pass

    def send_response(self, code, message=None):
        # Marca para que el capturador de errores no escriba una segunda
        # cabecera HTTP sobre una respuesta ya empezada (streams).
        self._respondido = True
        super().send_response(code, message)

    # ---------------- helpers de respuesta ----------------

    def send_json(self, status, obj, extra_headers=None):
        data = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def send_raw(self, status, data, content_type="application/json",
                 extra_headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def router_error(self, status, message, extra_headers=None, **extra):
        body = {"error": {"type": "router_error", "message": message}}
        body["error"].update(extra)
        self.send_json(status, body, extra_headers=extra_headers)

    def _serve_dashboard(self):
        """Sirve el panel web (dashboard.html junto al script)."""
        try:
            with open(os.path.join(BASE_DIR, "dashboard.html"), "rb") as fh:
                data = fh.read()
        except OSError:
            self.router_error(404, "dashboard.html no encontrado.")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError):
            pass

    # ---------------- GET ----------------

    def do_GET(self):
        begin_request()
        try:
            if _SHUTTING_DOWN.is_set():
                self.close_connection = True
                self.router_error(503, "Router apagandose; intenta de nuevo.",
                                  extra_headers={"Connection": "close"})
                return
            self._handle_get()
        finally:
            end_request()

    def _handle_get(self):
        path = self.path.split("?")[0].rstrip("/")
        if path in ("", "/", "/dashboard", "/dashboard.html"):
            self._serve_dashboard()
            return
        if path in ("/v1/models", "/models"):
            self.send_json(200, {
                "object": "list",
                "data": models_list(),
            })
            return
        if path in ("/health", "/v1/health"):
            now = time.time()
            with _PAUSA_LOCK:
                paused = {
                    m: max(0, int(until - now))
                    for m, until in EN_PAUSA.items() if until > now
                }
            self.send_json(200, {
                "status": "ok",
                "cooldown_seconds": COOLDOWN,
                "max_cooldown_seconds": MAX_COOLDOWN,
                "request_timeout_seconds": REQUEST_TIMEOUT,
                "classifier": {
                    "models": CLASSIFIER_MODELS,
                    "timeout_seconds": CLASSIFIER_TIMEOUT,
                    "cache_ttl_seconds": CLASSIFIER_CACHE_TTL,
                    "fallback": "reglas por keywords",
                },
                "fallback_order": FALLBACK_ORDER,
                "max_pause_wait_seconds": MAX_PAUSE_WAIT,
                "max_payload_bytes": MAX_PAYLOAD_BYTES,
                "provider_max_payload": PROVIDER_MAX_PAYLOAD,
                "default_context_limit": DEFAULT_CONTEXT_LIMIT,
                "context_limits": CONTEXT_LIMITS,
                "shutdown_grace_seconds": SHUTDOWN_GRACE,
                "provider_concurrency": PROVIDER_CONCURRENCY,
                "tool_incapable": sorted(TOOL_INCAPABLE),
                "log": {
                    "path": LOG_PATH,
                    "max_bytes": LOG_MAX_BYTES,
                    "backups": LOG_BACKUPS,
                },
                "state_path": STATE_PATH,
                "paused": paused,
                "stats": stats_snapshot(),
                "forced_models": sorted(FORCED_CHAINS),
                "routes": ROUTES,
            })
            return
        self.router_error(404, f"Ruta desconocida: {self.path}")

    # ---------------- POST ----------------

    def do_POST(self):
        self._respondido = False
        begin_request()
        try:
            if _SHUTTING_DOWN.is_set():
                self.close_connection = True
                self.router_error(503, "Router apagandose; intenta de nuevo.",
                                  extra_headers={"Connection": "close"})
                return
            self._handle_post()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            log(f"ERROR no controlado ({type(exc).__name__}): {exc}")
            if not getattr(self, "_respondido", False):
                try:
                    self.router_error(500, "Error interno del router.")
                except Exception:
                    pass
        finally:
            end_request()

    def _handle_post(self):
        path = self.path.split("?")[0].rstrip("/")
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self.router_error(404, f"Ruta desconocida: {self.path}")
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0:
            self.close_connection = True
            self.router_error(400, "Content-Length invalido.")
            return
        if length > MAX_PAYLOAD_BYTES:
            self.close_connection = True
            self.router_error(
                413,
                f"Payload demasiado grande: {length} bytes "
                f"(maximo {MAX_PAYLOAD_BYTES}).",
            )
            return
        if not length:
            self.close_connection = True
            self.router_error(411, "Falta Content-Length o el cuerpo esta vacio.")
            return
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw or b"{}")
        except Exception as exc:
            self.router_error(400, f"JSON invalido: {exc}")
            return
        if not isinstance(payload, dict):
            self.router_error(400, "El cuerpo JSON debe ser un objeto.")
            return

        messages = payload.get("messages")
        if messages is None:
            messages = []
        if not isinstance(messages, list) \
                or any(not isinstance(msg, dict) for msg in messages):
            self.router_error(400, "messages debe ser una lista de objetos.")
            return

        for key in ("max_tokens", "max_completion_tokens"):
            raw_budget = payload.get(key)
            if raw_budget is None:
                continue
            try:
                budget = int(raw_budget)
            except (TypeError, ValueError):
                self.router_error(
                    400, f"{key} debe ser un numero entero (o -1).")
                return
            if budget < -1:
                self.router_error(
                    400, f"{key} no puede ser menor que -1.")
                return
        want_stream = bool(payload.get("stream"))
        has_tools = bool(payload.get("tools"))
        vision_needed = needs_vision(messages)

        requested = payload.get("model")
        resolved = resolve_requested(requested, has_tools, vision_needed)
        if resolved == "desconocido":
            log(f"MODELO desconocido {requested!r}; clasifico normal")
            resolved = None
        if resolved:
            _, category, chain = resolved
            source = "forzado"
            if vision_needed:
                log(f"FORZADO {requested!r} + imagen -> vision "
                    f"({chain[0][0] if chain else 'sin candidatos'})")
        else:
            category, source = classify(messages)
            chain = candidate_models(category, has_tools)
        self.router_source = source

        estimado = estimate_tokens(payload)

        def collect():
            found, waiting, too_big, too_heavy = [], [], [], []
            for model, route_cat in chain:
                limite = context_limit(model)
                if estimado > limite:
                    too_big.append({
                        "model": model,
                        "estimated_tokens": estimado,
                        "context_limit": limite,
                    })
                    continue
                tope = provider_payload_limit(model)
                if length > tope:
                    too_heavy.append({
                        "model": model,
                        "provider": split_model(model)[2],
                        "payload_bytes": length,
                        "provider_limit": tope,
                    })
                    continue
                left = paused_remaining(model)
                if left:
                    waiting.append({"model": model, "retry_in": left})
                else:
                    found.append((model, route_cat))
            return found, waiting, too_big, too_heavy

        candidates, skipped, contexto, pesados = collect()
        log(f"POST /v1/chat/completions cat={category} fuente={source} "
            f"stream={want_stream} tools={has_tools} vision={int(vision_needed)} "
            f"pedido={requested!r} candidatos={len(candidates)} "
            f"tokens~{estimado} bytes={length}")
        if contexto:
            log(f"CONTEXTO estimado~{estimado}: omito {len(contexto)} modelo(s) "
                f"con ventana menor: "
                + ", ".join(f"{x['model']} ({x['context_limit']})"
                            for x in contexto[:5]))
        if pesados:
            log(f"PAYLOAD {length} bytes: omito {len(pesados)} modelo(s) cuyo "
                f"proveedor acepta menos: "
                + ", ".join(f"{x['model']} ({x['provider_limit']})"
                            for x in pesados[:5]))

        if not candidates:
            # Todos en pausa: esperar al que menos le falta y probarlo igual,
            # en vez de devolver 503 al instante.
            paused = [(m, c, paused_remaining(m)) for m, c in chain
                      if estimado <= context_limit(m)
                      and length <= provider_payload_limit(m)]
            paused = [p for p in paused if p[2] > 0]
            if paused:
                model, route_cat, wait = min(paused, key=lambda p: p[2])
                wait = max(0, min(wait, MAX_PAUSE_WAIT))
                log(f"Todos en pausa; espero {wait}s y pruebo {model} igual")
                if wait:
                    time.sleep(wait)
                candidates, skipped, contexto, pesados = collect()
                if not candidates:
                    candidates = [(model, route_cat)]
            elif contexto:
                # Ningun modelo de la cadena tiene ventana suficiente.
                mayor = max(context_limit(m) for m, _ in chain)
                self.router_error(
                    400,
                    "La peticion no cabe en la ventana de contexto de ningun "
                    "modelo disponible.",
                    code="context_length_exceeded",
                    estimated_tokens=estimado,
                    largest_context_limit=mayor,
                    omitted=contexto[:8],
                )
                return
            elif pesados:
                # Ningun modelo de la cadena acepta un cuerpo tan grande.
                self.router_error(
                    413,
                    f"El payload pesa {length} bytes y ningun modelo "
                    f"disponible acepta ese tamano.",
                    code="payload_too_large",
                    payload_bytes=length,
                    provider_limits=PROVIDER_MAX_PAYLOAD,
                    omitted=pesados[:8],
                )
                return
            else:
                self.router_error(
                    503,
                    "No hay modelos disponibles para esta categoria "
                    "(pausados o sin soporte de tools).",
                    category=category,
                    paused=skipped,
                )
                return

        errors = []
        for model, route_cat in candidates:
            started = time.time()
            kind = split_model(model)[2]
            sem = _PROVIDER_SEMS.get(kind)
            acquired = (sem.acquire(timeout=PROVIDER_ACQUIRE_TIMEOUT)
                        if sem else True)
            if not acquired:
                log(f"CONCURRENCIA {kind}: {model} omitido")
                errors.append({"model": model,
                               "error": "limite de concurrencia del proveedor"})
                continue
            try:
                upstream_payload = upstream_payload_for(payload, model)
                try:
                    resp = upstream_call(model, upstream_payload)
                except urllib.error.HTTPError as exc:
                    detail = ""
                    try:
                        detail = exc.read()[:800].decode("utf-8", "replace")
                    except Exception:
                        pass
                    low = detail.lower()
                    if is_context_error(exc.code, detail):
                        # La peticion no cabe: el modelo esta sano. No se
                        # pausa; se prueba el siguiente de la cadena.
                        log(f"CONTEXTO {model}: el upstream dice que no cabe "
                            f"(estimado~{estimado}); no se pausa")
                        record_stat(model, False, time.time() - started,
                                    "context_length_exceeded")
                        errors.append({
                            "model": model,
                            "status": exc.code,
                            "error": "context_length_exceeded",
                            "detail": detail[:300],
                        })
                        continue
                    if has_tools and exc.code in (400, 404, 422) \
                            and ("tool" in low or "function" in low):
                        mark_tool_incapable(model, detail)
                    wait = pause_seconds_for(exc.code, exc.headers, detail)
                    if wait > 0:
                        set_pause(model, f"HTTP {exc.code}: {detail[:160]}", wait)
                    else:
                        log(f"SIN PAUSA {model}: HTTP {exc.code} (posible payload)")
                    record_stat(model, False, time.time() - started,
                                f"HTTP {exc.code}")
                    errors.append({"model": model, "status": exc.code,
                                   "detail": detail[:300]})
                    continue
                except Exception as exc:  # socket, timeout, etc.
                    set_pause(model, f"{type(exc).__name__}: {exc}")
                    record_stat(model, False, time.time() - started,
                                f"{type(exc).__name__}: {exc}")
                    errors.append({"model": model,
                                   "error": f"{type(exc).__name__}: {exc}"})
                    continue

                if want_stream:
                    handled = self._stream(resp, model, category, started,
                                           upstream_payload)
                else:
                    handled = self._buffered(resp, model, category, started,
                                             upstream_payload)

                if handled:
                    record_stat(model, True, time.time() - started)
                    log(f"OK {model} ({time.time() - started:.1f}s)")
                    return

                # El upstream devolvio un error dentro de la respuesta
                set_pause(model, "error en el cuerpo de la respuesta")
                record_stat(model, False, time.time() - started,
                            "error en el cuerpo")
                errors.append({"model": model, "error": "error en el cuerpo"})
                try:
                    resp.close()
                except Exception:
                    pass
            finally:
                if sem and acquired:
                    sem.release()

        if errors and all(e.get("error") == "context_length_exceeded"
                          for e in errors):
            mayor = max(context_limit(m) for m, _ in chain)
            self.router_error(
                400,
                "Ningun modelo disponible pudo aceptar la peticion por "
                "tamano de contexto.",
                code="context_length_exceeded",
                estimated_tokens=estimado,
                largest_context_limit=mayor,
                attempts=errors,
            )
            return

        self.router_error(
            502,
            "Ningun modelo de la categoria respondio correctamente.",
            category=category,
            classified_by=source,
            attempts=errors,
            paused=skipped,
        )

    # ---------------- modos de respuesta ----------------

    def _buffered(self, resp, model, category, started, payload=None):
        """Reenvia una respuesta JSON completa. True si fue valida."""
        try:
            data = resp.read()
        finally:
            try:
                resp.close()
            except Exception:
                pass
        err = looks_like_error(data)
        if err:
            log(f"FALLO {model}: {err[:200]}")
            return False
        if not data:
            return False
        # Modelos de razonamiento: si gastaron todo el presupuesto pensando,
        # el contenido llega vacio con finish_reason=length. Reintentar una
        # vez con mas max_tokens en el mismo modelo.
        if payload and empty_length_response(data):
            key = ("max_completion_tokens" if "max_completion_tokens" in payload
                   else "max_tokens")
            current = payload.get(key) or 512
            try:
                current = int(current)
            except (TypeError, ValueError):
                current = 512
            new_limit = min(8192, max(1024, current * 2))
            retry = dict(payload)
            retry[key] = new_limit
            log(f"REINTENTO {model}: contenido vacio (length), "
                f"{key} {current}->{new_limit}")
            try:
                resp2 = upstream_call(model, retry)
                try:
                    data2 = resp2.read()
                finally:
                    resp2.close()
            except Exception as exc:
                log(f"REINTENTO {model} fallo: {type(exc).__name__}: {exc}")
                return False
            if looks_like_error(data2) or not data2:
                return False
            data = data2
        self.send_raw(200, data, extra_headers={
            "X-Router-Model": model,
            "X-Router-Category": category,
            "X-Router-Classified-By": getattr(self, "router_source", ""),
        })
        return True

    def _stream(self, resp, model, category, started, payload=None):
        """Reenvia SSE. True si la respuesta fue valida.

        Los deltas se reenvian al momento, pero el cierre (finish_reason y
        [DONE]) se retiene hasta saber si hubo texto visible. Si el modelo se
        quedo sin presupuesto razonando, se reintenta una vez con mas tokens
        dentro del mismo stream y el cliente no nota el corte.
        """
        # Leemos hasta la primera linea (o EOF) para detectar errores JSON
        # antes de comprometer las cabeceras SSE.
        probe = b""
        try:
            while b"\n" not in probe and len(probe) < 65536:
                chunk = resp.read(1)
                if not chunk:
                    break
                probe += chunk
        except Exception as exc:
            log(f"FALLO stream {model}: {exc}")
            return False

        err = looks_like_error(probe)
        if err and b"\n" not in probe.strip():
            # Un JSON de error completo (sin lineas SSE)
            rest = b""
            try:
                rest = resp.read()
            except Exception:
                pass
            err = looks_like_error(probe + rest) or err
            log(f"FALLO stream {model}: {err[:200]}")
            return False

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Router-Model", model)
        self.send_header("X-Router-Category", category)
        self.send_header("X-Router-Classified-By",
                         getattr(self, "router_source", ""))
        self.end_headers()

        def write_chunk(data):
            self.wfile.write(f"{len(data):X}\r\n".encode("ascii"))
            self.wfile.write(data)
            self.wfile.write(b"\r\n")
            self.wfile.flush()

        estado = {"visible": False, "fin": None, "fin_linea": None,
                  "cola": b""}

        def enviar(linea):
            write_chunk(linea + b"\n\n")

        def procesar(raw):
            """Parte el SSE en lineas: deltas fuera, cierre retenido."""
            estado["cola"] += raw
            while b"\n" in estado["cola"]:
                linea, estado["cola"] = estado["cola"].split(b"\n", 1)
                linea = linea.strip()
                if not linea.startswith(b"data:"):
                    continue  # comentarios y keepalive
                dato = linea[5:].strip()
                if dato == b"[DONE]":
                    continue
                try:
                    obj = json.loads(dato)
                except Exception:
                    enviar(linea)
                    continue
                fin, visible = None, False
                for eleccion in obj.get("choices") or []:
                    delta = eleccion.get("delta") or {}
                    if delta.get("content") or delta.get("tool_calls"):
                        visible = True
                    if eleccion.get("finish_reason"):
                        fin = eleccion["finish_reason"]
                if fin:
                    # El cierre se reenvia al final, pero SIEMPRE se reenvia:
                    # sin finish_reason el cliente cree que el stream se corto
                    # y reintenta en bucle (justo lo que pasa al pensar o usar
                    # herramientas).
                    estado["fin"], estado["fin_linea"] = fin, linea
                if visible:
                    estado["visible"] = True
                if not fin:
                    enviar(linea)

        def bombear(stream):
            while True:
                trozo = stream.read(8192)
                if not trozo:
                    break
                procesar(trozo)
            if estado["cola"].strip():
                procesar(b"\n")

        intentos = 0
        try:
            if probe:
                procesar(probe)
            while True:
                intentos += 1
                bombear(resp)
                resp.close()
                if (estado["visible"] or intentos > 1 or not payload
                        or estado["fin"] != "length"):
                    break
                clave = token_key(payload)
                actual = token_budget(payload, clave)
                if actual is None or actual < 0:
                    break
                nuevo = min(8192, max(REASONING_MIN_TOKENS, actual * 2))
                if nuevo <= actual:
                    break
                log(f"REINTENTO stream {model}: sin contenido (length), "
                    f"{clave} {actual}->{nuevo}")
                payload = dict(payload)
                payload[clave] = nuevo
                cierre_previo = (estado["fin"], estado["fin_linea"])
                estado["fin"], estado["fin_linea"] = None, None
                try:
                    resp = upstream_call(model, payload)
                except Exception as exc:
                    log(f"REINTENTO stream {model} fallo: "
                        f"{type(exc).__name__}: {exc}")
                    estado["fin"], estado["fin_linea"] = cierre_previo
                    break
            if estado["fin_linea"]:
                enviar(estado["fin_linea"])
            write_chunk(b"data: [DONE]\n\n")
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            log(f"Cliente desconectado durante stream {model}")
        finally:
            try:
                resp.close()
            except Exception:
                pass
        return True


class RouterHTTPServer(ThreadingHTTPServer):
    """ThreadingHTTPServer que no imprime tracebacks si el cliente corta.

    Un cliente que abre el socket y lo cierra sin enviar la linea de peticion
    provoca ConnectionResetError dentro de socketserver, antes de llegar al
    handler. No es un fallo del router y no debe llenar el journal.
    """
    daemon_threads = True

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError,
                            ConnectionAbortedError)):
            log(f"Cliente desconectado antes de la peticion "
                f"({type(exc).__name__})")
            return
        super().handle_error(request, client_address)


def main():
    load_state()
    server = RouterHTTPServer((HOST, PORT), RouterHandler)
    server.daemon_threads = True
    log(f"Router escuchando en http://{HOST}:{PORT}")
    log(f"  gemini    -> {GEMINI_BASE} "
        f"({'key ' + GEMINI_KEY_SOURCE if not GEMINI_KEY.endswith('AQUI') else 'key PENDIENTE'})")
    log(f"  openrouter-> {OPENROUTER_BASE} "
        f"({'key ' + OPENROUTER_KEY_SOURCE if not OPENROUTER_KEY.endswith('AQUI') else 'key PENDIENTE'})")
    log(f"  nvidia    -> {NVIDIA_BASE} "
        f"({'key ' + NVIDIA_KEY_SOURCE if not NVIDIA_KEY.endswith('AQUI') else 'key PENDIENTE'})")
    log(f"  pollinations -> {POLLINATIONS_BASE} (keyless)")
    log(f"  clasificador -> {' -> '.join(CLASSIFIER_MODELS)} "
        f"(timeout {CLASSIFIER_TIMEOUT}s, respaldo: reglas)")
    log(f"  cooldown  -> {COOLDOWN}s (max {MAX_COOLDOWN}s)")
    log(f"  timeout modelos -> {REQUEST_TIMEOUT}s")
    log(f"  concurrencia -> {PROVIDER_CONCURRENCY}")
    log(f"  payload max -> router {MAX_PAYLOAD_BYTES}; "
        + ", ".join(f"{k} {v}" for k, v in PROVIDER_MAX_PAYLOAD.items()))
    log(f"  log -> {LOG_PATH} (rota a {LOG_MAX_BYTES} bytes, "
        f"{LOG_BACKUPS} backups)")
    log(f"  estado -> {STATE_PATH}")
    log(f"  payload max -> {MAX_PAYLOAD_BYTES} bytes | "
        f"apagado ordenado -> {SHUTDOWN_GRACE}s")

    def request_shutdown(signum, _frame):
        if _SHUTTING_DOWN.is_set():
            return
        _SHUTTING_DOWN.set()
        log(f"Senal {signum}: dejo de aceptar peticiones "
            f"({active_requests()} en curso)")
        # shutdown() espera a que serve_forever salga; va en otro hilo.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, request_shutdown)
    signal.signal(signal.SIGINT, request_shutdown)

    try:
        server.serve_forever()
    finally:
        server.server_close()
        deadline = time.time() + SHUTDOWN_GRACE
        with _ACTIVE_COND:
            while _ACTIVE_COUNT > 0 and time.time() < deadline:
                _ACTIVE_COND.wait(min(1.0, max(0.0, deadline - time.time())))
            pending = _ACTIVE_COUNT
        save_state()
        log(f"Router detenido (peticiones sin terminar: {pending})")


if __name__ == "__main__":
    main()
