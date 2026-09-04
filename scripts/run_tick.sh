#!/bin/bash
# run_tick.sh — una pasada de mantenimiento del grid, pensada para launchd.
#
# launchd lo invoca cada 900 s mientras el Mac esté despierto
# (ver deploy/com.gridbot.tick.plist). Si una pasada anterior sigue viva,
# launchd se salta la siguiente: nunca se solapan.
#
# El estado vive en ./state (state.json + history.jsonl). NO se usa la rama
# bot-state: eso era solo para GitHub Actions.

REPO="/Users/migueldelgado/binance-grid-bot"
cd "$REPO" || exit 1

export STATE_DIR="./state"
mkdir -p state
LOG="state/cron.log"

# Recorta el log si crece demasiado (~4000 líneas -> últimas 2000).
if [ -f "$LOG" ] && [ "$(wc -l < "$LOG")" -gt 4000 ]; then
  tail -n 2000 "$LOG" > "$LOG.tmp" && mv "$LOG.tmp" "$LOG"
fi

{
  echo "===== tick $(date '+%Y-%m-%d %H:%M:%S %z') ====="
  "$REPO/.venv/bin/python3" -m bot.main
  echo "----- fin tick (exit $?) -----"
  # Paper-trade en la sombra del seguidor de tendencia (sin dinero real).
  "$REPO/.venv/bin/python3" -m scripts.paper_trend
  echo "----- fin paper_trend (exit $?) -----"
  echo
} >> "$LOG" 2>&1
