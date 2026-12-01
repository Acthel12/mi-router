#!/usr/bin/env bash
# Lanza una tarea autonoma en OpenCode con un modelo forzado del router.
# Pensado para dejar trabajando toda la noche (Kimi por defecto).
set -euo pipefail

MODEL="${OVERNIGHT_MODEL:-kimi}"
HOURS="${OVERNIGHT_HOURS:-8}"
DIR="$PWD"
FG=0
WORKTREE=""
ARGS=()

usage() {
  cat <<'EOF'
Uso:
  overnight.sh [opciones] "tarea"
  overnight.sh [opciones] tarea.md

Opciones:
  --dir DIR        Directorio donde trabajar (por defecto: actual)
  --model ALIAS    kimi (por defecto), nemotron o gemini
  --hours N        Limite de tiempo (por defecto: 8)
  --worktree NAME  Corre en un git worktree aparte (mas seguro)
  --fg             Primer plano (por defecto: segundo plano)
  -h, --help       Esta ayuda
EOF
}

while [ $# -gt 0 ]; do
  case "$1" in
    --dir) DIR="${2:?falta DIR}"; shift 2 ;;
    --model) MODEL="${2:?falta ALIAS}"; shift 2 ;;
    --hours) HOURS="${2:?falta N}"; shift 2 ;;
    --worktree) WORKTREE="${2:?falta NAME}"; shift 2 ;;
    --fg) FG=1; shift ;;
    -h|--help) usage; exit 0 ;;
    --) shift; ARGS+=("$@"); break ;;
    -*) echo "Opcion desconocida: $1" >&2; usage; exit 1 ;;
    *) ARGS+=("$1"); shift ;;
  esac
done

if [ ${#ARGS[@]} -eq 0 ]; then
  usage
  exit 1
fi

# Si el unico argumento es un archivo, se usa su contenido como tarea.
if [ ${#ARGS[@]} -eq 1 ] && [ -f "${ARGS[0]}" ]; then
  TASK="$(cat "${ARGS[0]}")"
else
  TASK="${ARGS[*]}"
fi

curl -s --max-time 3 http://127.0.0.1:4000/health >/dev/null \
  || { echo "El router no responde en :4000. Arrancalo con: systemctl --user start mi-router.service" >&2; exit 1; }

cd "$DIR"
mkdir -p .overnight
LOG="$PWD/.overnight/$(date +%Y%m%d-%H%M%S).log"
TITLE="Overnight $(date +%F) $(basename "$PWD")"

PREP="Trabaja de forma autonoma hasta completar la tarea. No pidas confirmacion.
Avanza en pasos pequenos, ejecuta pruebas cuando aplique y guarda el progreso.
Si algo te bloquea, documenta el estado y continua con la siguiente parte.
Al terminar, resume los cambios y como verificarlos."

PROMPT="$PREP

TAREA:
$TASK"

if [ -n "$WORKTREE" ]; then
  CMD=(timeout "${HOURS}h" opencode run --standalone --worktree "$WORKTREE" \
       --model "mi-router/$MODEL" --auto --title "$TITLE" "$PROMPT")
else
  CMD=(timeout "${HOURS}h" opencode run --standalone \
       --model "mi-router/$MODEL" --auto --title "$TITLE" "$PROMPT")
fi

if [ "$FG" -eq 1 ]; then
  echo "Primer plano | modelo mi-router/$MODEL | log: $LOG"
  set +e
  "${CMD[@]}" 2>&1 | tee "$LOG"
  code=${PIPESTATUS[0]}
  set -e
  echo "Termino con codigo $code"
  exit "$code"
else
  setsid nohup "${CMD[@]}" >"$LOG" 2>&1 </dev/null &
  PID=$!
  echo "$PID" > .overnight/pid
  echo "Lanzado en segundo plano."
  echo "  modelo: mi-router/$MODEL"
  echo "  PID:    $PID"
  echo "  log:    $LOG"
  echo "  limite: $HOURS h"
  echo "  seguir: tail -f \"$LOG\""
fi
