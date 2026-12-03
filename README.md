# mi-router

Router local en Python (solo stdlib) que expone una API compatible con OpenAI
en `http://127.0.0.1:4000` y elige modelo automáticamente según la petición.

## Archivos

| Archivo | Qué es |
|---|---|
| `router.py` | Implementación completa |
| `mi-router.service` | Unidad systemd de usuario (copia de referencia) |
| `opencode.jsonc` | Config del provider `mi-router` (copia de referencia) |
| `router.log` | Log con rotación (5 MB × 2) |
| `router-state.json` | Pausas y estadísticas persistidas |

## Instalación

La unidad real debe estar en `~/.config/systemd/user/`:

```bash
cp mi-router.service ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now mi-router.service
loginctl enable-linger "$USER"   # arranca aunque no haya sesión abierta
```

`opencode.jsonc` debe estar en `~/.config/opencode/` (OpenCode lo exige ahí).
Este repo guarda una copia; si lo editas, cópialo de vuelta.

## Uso

```bash
curl -s localhost:4000/health
curl -s localhost:4000/v1/models
curl -s localhost:4000/v1/chat/completions \
  -H 'Content-Type: application/json' \
  -d '{"model":"auto","messages":[{"role":"user","content":"hola"}]}'
```

## Forzar un modelo

El campo `"model"` acepta alias además de `auto`:

| `model` | Efecto |
|---|---|
| `auto` | Clasifica y elige (normal) |
| `kimi` | Kimi K3.1 Pro; si falla, Gemini 3.8 → Ernie 5.5 → Nemotron Ultra |
| `nemotron` | Nemotron Ultra → Lightning → Gemini 3.8 |
| `gemini` | Gemini 3.8 → 3.5 Lite |
| `glm` | GLM 5.3 Flash (1M de contexto, lento) → Gemini 3.8 → 3.5 Lite |
| `codigo`, `compleja`, `rapida`, `general`, `vision` | Esa categoría con su cadena normal |

También acepta un ID exacto de las rutas, p. ej. `nvidia/moonshotai/kimi-k3.1-pro`.

### Orden por capacidad

El orden base de las cadenas es el Artificial Analysis Intelligence Index
(nov 2026): Kimi 47, Gemini 3.8 y Ernie 5.5 31, GLM 5.3 Flash 28,
Nemotron Super VL 14, Nemotron Ultra y Gemini 3.5 Lite 12, Lightning 6,
Gemma 4 4. Kimi va primero en `codigo`, `compleja` y `general`. `rapida`
prioriza latencia. En `general`, GLM (~100 s al primer token) y Gemma
(~27 s) quedan al final para no bloquear la cadena.

### Imágenes

Se mira la última entrada, no todo el historial:

- Un mensaje con imagen va a `vision`.
- Un turno de solo texto tras una imagen vuelve a clasificarse normal.
- Si ese texto pregunta por la imagen anterior (`imagen`, `foto`, `captura`,
  `pantalla`, "qué ves"…), se queda en `vision`.
- Un modelo forzado que no ve imágenes (`kimi`, `nemotron`) usa los visuales de
  su cadena; si no tiene, la ruta de `vision`.
- Si el turno vuelve a un modelo sin visión, la imagen se **omite del cuerpo**
  antes de enviarlo (el texto se conserva). Así el proveedor no rechaza la
  petición entera con `multimodal processing is not enabled` o `No endpoints
  found that support image input`.

## Configuración por entorno

- `ROUTER_PORT` (4000), `ROUTER_HOST` (127.0.0.1)
- `ROUTER_LOG`, `ROUTER_STATE` (por defecto junto al script)
- `ROUTER_MAX_PAYLOAD_BYTES` (50 MB)
- `ROUTER_MAX_PAYLOAD_GOOGLE` (100 MB), `ROUTER_MAX_PAYLOAD_NVIDIA` (25 MB),
  `ROUTER_MAX_PAYLOAD_OPENROUTER` (50 MB),
  `ROUTER_MAX_PAYLOAD_POLLINATIONS` (16 000 bytes)
- `ROUTER_SHUTDOWN_GRACE` (30 s)
- `ROUTER_CLASSIFIER_MODEL`, `ROUTER_CLASSIFIER_FALLBACK`
- `ROUTER_CONCURRENCY_GOOGLE|NVIDIA|OPENROUTER|POLLINATIONS`
- `ROUTER_REASONING_MIN_TOKENS` (2048; `0` lo desactiva)

### Modelos que razonan

Kimi y los Nemotron de razonamiento gastan cientos de tokens en
`reasoning_content` antes de escribir. Con `max_tokens` bajo devolvían
contenido vacío:

- Si el cliente pide menos de 2048 tokens, el router sube el presupuesto solo
  para esos modelos.
- En streaming, el cierre (`finish_reason` y `[DONE]`) se retiene y, si no
  llegó ni una letra visible y el corte fue por `length`, se reintenta una vez
  con el doble de presupuesto dentro del mismo stream.
- El cierre se reenvía **siempre**, también cuando no hay texto y el modelo
  usó `tool_calls`. Sin `finish_reason` el cliente cree que el stream se cortó
  y reintenta en bucle.
- En modo normal ya se reintentaba; ahora lo hace con el mismo criterio.
- `max_tokens: -1` (ilimitado) no se toca.

### Ventanas de contexto

Los modelos tienen ventanas muy distintas (131k, 262k, 1M). El router no
manda la petición a ciegas al primero de la cadena:

- Conoce la ventana de cada modelo (`CONTEXT_LIMITS`) y estima la petición de
  forma conservadora: ~3 caracteres por token, 1600 por imagen, el JSON de
  `tools` y el presupuesto de salida completo (mínimo 2048 si el modelo
  razona; 8192 si `max_tokens` es `-1`).
- Omite los modelos cuya ventana es menor que la estimación y prueba el
  siguiente. Lo registra como `CONTEXTO ... omito N modelo(s)`.
- Si ningún modelo de la cadena tiene ventana suficiente, responde `400` con
  `code: context_length_exceeded`, `estimated_tokens` y
  `largest_context_limit`, sin llamar a ningún proveedor.
- Si un proveedor rechaza por contexto aunque la estimación dijera que cabía,
  el modelo **no se pausa** (está sano): se prueba el siguiente. Si todos
  fallan solo por contexto, el `400` es claro en vez de un `502`.
- `/v1/models` y `/health` exponen la ventana (`context` y
  `context_limits`).

OpenCode también recorta el historial antes de enviarlo, según
`limit.context` de `~/.config/opencode/opencode.jsonc`. Ahora `auto`,
`kimi`, `gemini` y `glm` declaran 1048576, y `nemotron` 262144 (la ventana
de Nemotron Ultra; si hace falta más, el router salta a Lightning/Gemini).

### Validación y límites

- `messages` debe ser una lista de objetos; otra forma responde `400`.
- `max_tokens` / `max_completion_tokens` deben ser enteros o `-1`; otro valor
  responde `400`.
- `Content-Length` inválido responde `400`, cuerpo vacío `411`, más de 50 MB
  `413` y JSON roto `400`.
- Un error no controlado responde `500` en JSON en vez de cortar la conexión.
- Si el clasificador responde algo que no es una categoría, no se pausa el
  modelo (sigue sirviendo para inferencia): se usa la clasificación por reglas.

### Límite de payload por proveedor

Cada proveedor corta el cuerpo a un tamaño distinto. El router no le envía
un cuerpo que su proveedor vaya a rechazar: salta al siguiente modelo de la
cadena y lo anota en el log como `PAYLOAD`. Si ningún modelo de la cadena
acepta el tamaño, responde `413` con `code: payload_too_large`.

| Proveedor | Tope | Origen |
|---|---|---|
| Google (Gemini) | 100 MB | documentado (50 MB si es PDF) |
| NVIDIA NIM | 25 MB | medido: 25 MB OK, 25,3 MB rechazado |
| OpenRouter | 50 MB | verificado con 50 MB |
| Pollinations | 16 000 bytes | documentado (~16 000 caracteres de prompt) |
| Router | 50 MB | `ROUTER_MAX_PAYLOAD_BYTES` |

El tope efectivo de Gemini y OpenRouter es 50 MB porque el router no acepta
más; se puede subir `ROUTER_MAX_PAYLOAD_BYTES` si hace falta. Los topes por
proveedor se exponen en `/health` (`provider_max_payload`) y por modelo en
`/v1/models` (`max_payload_bytes`).

Las credenciales se leen en solo lectura desde
`~/.local/share/opencode/opencode.db`; no se guardan aquí.

## Panel web (dashboard)

Abre **http://127.0.0.1:4000/** (o `/dashboard`). Es un `dashboard.html`
autocontenido, sin dependencias, servido por el propio router. Se actualiza
solo cada 5 s (botón para pasar a manual).

Muestra:

- **Resumen**: peticiones acumuladas, % de éxito, latencia media de las
  respuestas OK, modelos pausados y req/min (calculado en tu navegador con
  `localStorage`, no lo guarda el router).
- **Modelos**: OK/fallos, barra de éxito, latencia media, hora del último OK,
  último error, estado (listo / pausa con cuenta atrás en vivo), categorías,
  visión y marca `sin tools`.
- **Actividad local**: gráfico de req/min de los últimos 5 min.
- **Pausas activas**: modelo y tiempo restante.
- **Cadenas de respaldo**: orden de cada categoría con las pausas marcadas.
- **Configuración**: clasificador, timeouts, cooldown, concurrencia, topes de
  payload por proveedor, log y estado.
- **Probar modelos**: botón `▶` por modelo y `probar todos`. Lanza una
  petición real (`Responde solo: ok`, 16 tokens) al ID exacto y muestra
  `✓ latencia + texto` o el error. "Probar todos" va **de 2 en 2** (para no
  machacar los free tiers), con timeout de 120 s por modelo y botón de
  cancelar. **Gasta cuota real.** Los resultados se conservan entre
  refrescos hasta que vuelves a probar.
  **Clic en un resultado** abre el detalle completo: estado, HTTP, latencia,
  qué modelo respondió (`X-Router-Model`), el texto entero o el JSON del
  error (con el detalle del upstream y los intentos), y botón para copiarlo.
  Se cierra con `Esc`, `✕` o clic fuera.

Los contadores son los del proceso actual (`/health` → `stats`); se reinician
si borras `router-state.json`.

## Reiniciar

```bash
systemctl --user restart mi-router.service
```
