#!/usr/bin/env bash
# Arranca la base terrestre con la SIMULACIÓN REALISTA (sin CanSat ni receptor).
# Abre http://localhost:8000 — el dashboard queda EN VIVO de inmediato.
# El cohete despega al terminar la cuenta regresiva / "Lanzar ahora" del
# dashboard, o solo tras 30 s (CANSAT_SIM_ESPERA_LANZAMIENTO_S, 0 = solo a mano).
# Botón CSV del dashboard = descarga; al cerrar (Ctrl+C) también queda
# datos/vuelo_XXXX_*.csv.
cd "$(dirname "$0")"
export CANSAT_FUENTE=simulador
exec .venv/bin/uvicorn app.main:app --host 0.0.0.0 --port "${PUERTO:-8000}"
