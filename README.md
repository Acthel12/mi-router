# mi-router

Router local en Python (solo stdlib) que expone una API compatible con OpenAI
en `http://127.0.0.1:4000` y elige modelo automáticamente según la petición.

## Archivos

| Archivo | Qué es |
|---|---|
| `router.py` | Implementación completa |
| `overnight.sh` | Lanzador de tareas autónomas (Kimi por defecto) |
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
| `kimi` | Kimi K3.1 Pro; si falla, Nemotron Ultra → Gemini 3.8 |
| `nemotron` | Nemotron Ultra → Lightning → Gemini 3.8 |
| `gemini` | Gemini 3.8 → 3.5 Lite |
| `codigo`, `compleja`, `rapida`, `general`, `vision` | Esa categoría con su cadena normal |

También acepta un ID exacto de las rutas, p. ej. `nvidia/moonshotai/kimi-k3.1-pro`.

## Trabajo nocturno con Kimi

`overnight.sh` lanza OpenCode en modo agente, sin interfaz y con auto-aprobación:

```bash
chmod +x overnight.sh
./overnight.sh "Revisa el proyecto y arregla los tests que fallan"
./overnight.sh --dir ~/Proyectos/mi-app --hours 10 tarea.md
./overnight.sh --dir ~/Proyectos/mi-app --worktree kimi-noche tarea.md
```

- Corre en segundo plano (`setsid`): sobrevive al cierre de la terminal.
- Log en `<dir>/.overnight/`; para seguirlo: `tail -f .overnight/*.log`.
- `timeout` corta el trabajo a las N horas (8 por defecto).
- `--worktree` aísla los cambios en una rama/worktree de git (recomendado).

Kimi va a ~1.5–2 tok/s: lento pero constante. Consume cuota de NVIDIA
(~1000 req/mes compartidas con los demás modelos de ese proveedor).

## Configuración por entorno

- `ROUTER_PORT` (4000), `ROUTER_HOST` (127.0.0.1)
- `ROUTER_LOG`, `ROUTER_STATE` (por defecto junto al script)
- `ROUTER_MAX_PAYLOAD_BYTES` (10 MB)
- `ROUTER_SHUTDOWN_GRACE` (30 s)
- `ROUTER_CLASSIFIER_MODEL`, `ROUTER_CLASSIFIER_FALLBACK`
- `ROUTER_CONCURRENCY_GOOGLE|NVIDIA|OPENROUTER|POLLINATIONS`

Las credenciales se leen en solo lectura desde
`~/.local/share/opencode/opencode.db`; no se guardan aquí.

## Reiniciar

```bash
systemctl --user restart mi-router.service
```
